"""Concurrency cases on PostgreSQL 18. Launched only by qa_identity_mfa_pg18.py.

Real Flask app, real restricted runtime login, one database connection per
thread. Interleavings are made deterministic in two ways:
  * a named pause point stops the request thread after it has read the
    account and before its conditional UPDATE (or after it has committed);
  * a separate connection holds the account row lock (SELECT ... FOR UPDATE)
    so that the operator's UPDATE and the request's UPDATE queue on it in a
    chosen order, verified through pg_stat_activity before releasing it.
PostgreSQL then re-evaluates the queued UPDATE's WHERE clause on the row the
first one committed (READ COMMITTED), which is what these cases prove.
"""
import os
import threading
import time
import uuid
from datetime import datetime
from unittest.mock import patch
from urllib.parse import urlsplit

import psycopg2
import pyotp
import pytest
from sqlalchemy import delete, update

URL = urlsplit(os.environ.get("DATABASE_URL", ""))
if (os.environ.get("IDENTITY_MFA_PG18_WORKER") != URL.path.lstrip("/")
        or not URL.path.lstrip("/").startswith("idmfa_cases_")
        or URL.hostname != "127.0.0.1"
        or URL.username != os.environ.get("IDENTITY_MFA_PG18_ROLE")
        or URL.username in (None, "postgres")):
    raise RuntimeError("Launch through tests/qa_identity_mfa_pg18.py only")

import mfa  # noqa: E402
from app import app, limiter  # noqa: E402
from models import User, db  # noqa: E402

DOMAIN = "pg18.example.invalid"
PASSWORD = "synthetic admin passphrase"
WAIT = 20


def raw_connection():
    return psycopg2.connect(host=URL.hostname, port=URL.port, user=URL.username,
                            password=URL.password, dbname=URL.path.lstrip("/"),
                            connect_timeout=5)


@pytest.fixture(autouse=True)
def isolated():
    limiter.enabled = False
    app.config.update(MFA_ENFORCEMENT=False, OWNER_USER_ID="")
    yield
    with app.app_context():
        db.session.execute(delete(User).where(User.email.like(f"%@{DOMAIN}")))
        db.session.commit()
        db.session.remove()


def test_worker_runs_as_the_restricted_runtime_login():
    with raw_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT r.rolsuper, r.rolbypassrls, current_user FROM pg_roles r "
                    "WHERE r.rolname = current_user")
        superuser, bypass, name = cur.fetchone()
    assert (superuser, bypass, name) == (False, False, URL.username)
    with app.app_context():
        assert db.session.execute(db.text("SELECT current_user")).scalar() == URL.username


# ── helpers ───────────────────────────────────────────────────────────────────

def make_admin():
    email = f"admin-{uuid.uuid4().hex[:10]}@{DOMAIN}"
    with app.app_context():
        user = User(email=email, role="admin", is_active=True, email_verified_at=datetime.utcnow())
        user.set_password(PASSWORD)
        db.session.add(user)
        db.session.commit()
        return user.id, email


def login(email):
    client = app.test_client()
    response = client.post("/api/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.json
    return client


def row(user_id, *columns):
    with app.app_context():
        result = db.session.execute(
            db.select(*(getattr(User, c) for c in columns)).where(User.id == user_id)).one()
        db.session.remove()
        return tuple(result)


def set_columns(user_id, **values):
    with app.app_context():
        db.session.execute(update(User).where(User.id == user_id).values(**values))
        db.session.commit()
        db.session.remove()


def operator(action, user_id):
    """The operator commands' own functions (the CLI only wraps them)."""
    with app.app_context():
        try:
            if action == "revoke":
                assert mfa.revoke_sessions(user_id, "operator")
            elif action == "suspend":
                assert mfa.set_owner_suspension(user_id, True)
            elif action == "reset":
                assert mfa.reset_factor(user_id)
            elif action == "reissue":
                mfa.issue_grant(user_id)
            else:
                raise ValueError(action)
        finally:
            db.session.remove()


class Worker(threading.Thread):
    def __init__(self, name, fn):
        super().__init__(name=name, daemon=True)
        self.fn, self.result, self.error = fn, None, None

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001 - reported by finish()
            self.error = exc

    def finish(self):
        self.join(WAIT * 2)
        assert not self.is_alive(), f"{self.name} did not finish"
        if self.error is not None:
            raise self.error
        return self.result


class Pause:
    """Stop thread `thread` at mfa.<target> (before it, or after it returns)."""

    def __init__(self, target, *, thread="request", after=False, when=None, owner=mfa):
        self.owner, self.target, self.thread = owner, target, thread
        self.after, self.when = after, when
        self.reached, self.go = threading.Event(), threading.Event()
        self.real = getattr(owner, target)

    def _stop(self):
        self.reached.set()
        assert self.go.wait(WAIT), f"pause at {self.target} never released"

    def wrapper(self, *args, **kwargs):
        mine = threading.current_thread().name == self.thread and not self.reached.is_set()
        if mine and not self.after:
            self._stop()
        result = self.real(*args, **kwargs)
        if mine and self.after and (self.when is None or self.when(result)):
            self._stop()
        return result

    def __enter__(self):
        self._patch = patch.object(self.owner, self.target, side_effect=self.wrapper)
        self._patch.__enter__()
        return self

    def __exit__(self, *exc):
        self.go.set()
        return self._patch.__exit__(*exc)

    def wait(self):
        assert self.reached.wait(WAIT), f"{self.thread} never reached {self.target}"

    def release(self):
        self.go.set()


class RowLock:
    """Hold the account row lock in a separate connection."""

    def __init__(self, user_id):
        self.user_id = user_id

    def __enter__(self):
        self.conn = raw_connection()
        self.monitor = raw_connection()
        self.monitor.autocommit = True
        with self.conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (self.user_id,))
            cur.execute("SELECT pg_backend_pid()")
            self.pid = cur.fetchone()[0]
        return self

    def waiting(self):
        with self.monitor.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock' AND pid NOT IN (%s, pg_backend_pid())",
                        (self.pid,))
            return cur.fetchone()[0]

    def wait_for(self, count):
        deadline = time.monotonic() + WAIT
        while self.waiting() < count:
            assert time.monotonic() < deadline, f"expected {count} sessions waiting on the row lock"
            time.sleep(0.02)

    def release(self):
        self.conn.rollback()

    def __exit__(self, *exc):
        self.conn.rollback()
        self.conn.close()
        self.monitor.close()


def enrolment_in_progress():
    user_id, email = make_admin()
    client = login(email)
    with app.app_context():
        grant = mfa.issue_grant(user_id)
        db.session.remove()
    started = client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
    assert started.status_code == 200, started.json
    return user_id, email, client, grant, started.json["secret"]


def confirm(client, grant, secret):
    return lambda: client.post("/api/mfa/enroll/confirm",
                               json={"grant": grant, "code": pyotp.TOTP(secret).now()})


def enrolled_admin():
    user_id, email, client, grant, secret = enrolment_in_progress()
    done = confirm(client, grant, secret)()
    assert done.status_code == 200, done.json
    return user_id, email, secret, done.json["recovery_codes"]


def cookie_is_dead(client):
    return client.get("/api/me").json["user"] is None


ACTIONS = ["revoke", "suspend", "reset", "reissue"]
REVOKING = ["revoke", "suspend", "reset"]


def race_on_row_lock(user_id, request_fn, action, *, operator_first, target, **pause):
    """Queue the operator's UPDATE and the request's UPDATE on the row lock, in order."""
    with Pause(target, **pause) as point:
        request = Worker("request", request_fn)
        request.start()
        point.wait()                      # the request read the account; its UPDATE is next
        with RowLock(user_id) as lock:
            op = Worker("operator", lambda: operator(action, user_id))
            if operator_first:
                op.start()
                lock.wait_for(1)
                point.release()
                lock.wait_for(2)
            else:
                point.release()
                lock.wait_for(1)
                op.start()
                lock.wait_for(2)
            lock.release()
            response = request.finish()
            op.finish()
    return response


def commit_in_between(user_id, request_fn, action, *, target, **pause):
    """Commit the operator action while the request is stopped at the pause point."""
    with Pause(target, **pause) as point:
        request = Worker("request", request_fn)
        request.start()
        point.wait()
        operator(action, user_id)
        point.release()
        return request.finish()


# ── confirmation ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action", ACTIONS)
def test_operator_commits_between_the_read_and_the_activation(action):
    user_id, _, client, grant, secret = enrolment_in_progress()
    version = row(user_id, "session_version")[0]
    response = commit_in_between(user_id, confirm(client, grant, secret), action,
                                 target="_new_recovery_codes")
    assert response.status_code == 401
    assert row(user_id, "mfa_enabled_at", "mfa_secret_encrypted") == (None, None)
    assert row(user_id, "session_version")[0] == (version if action == "reissue" else version + 1)


@pytest.mark.parametrize("action", ACTIONS)
def test_row_lock_queue_operator_first(action):
    user_id, _, client, grant, secret = enrolment_in_progress()
    response = race_on_row_lock(user_id, confirm(client, grant, secret), action,
                                operator_first=True, target="_new_recovery_codes")
    assert response.status_code == 401
    assert row(user_id, "mfa_enabled_at")[0] is None


@pytest.mark.parametrize("action", REVOKING)
def test_row_lock_queue_activation_first(action):
    user_id, _, client, grant, secret = enrolment_in_progress()
    version = row(user_id, "session_version")[0]
    response = race_on_row_lock(user_id, confirm(client, grant, secret), action,
                                operator_first=False, target="_new_recovery_codes")
    assert response.status_code == 200
    # Activation wrote version + 1, the operator version + 2: the cookie the
    # activation issued is dead, whatever order its own reads saw.
    assert row(user_id, "session_version")[0] == version + 2
    assert cookie_is_dead(client)
    assert (row(user_id, "mfa_enabled_at")[0] is None) == (action == "reset")


@pytest.mark.parametrize("action", REVOKING)
def test_revocation_between_activation_and_new_cookie(action):
    user_id, _, client, grant, secret = enrolment_in_progress()
    version = row(user_id, "session_version")[0]
    response = commit_in_between(user_id, confirm(client, grant, secret), action,
                                 target="finish_enrolment", after=True)
    assert response.status_code == 200 and response.json["signed_in"] is False
    assert row(user_id, "session_version")[0] == version + 2
    assert cookie_is_dead(client)


# ── enrolment start ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("action", ACTIONS)
def test_start_queued_behind_the_operator_stores_nothing(action):
    user_id, email = make_admin()
    client = login(email)
    with app.app_context():
        grant = mfa.issue_grant(user_id)
        db.session.remove()
    start = lambda: client.post("/api/mfa/enroll/start",  # noqa: E731
                                json={"grant": grant, "password": PASSWORD})
    response = race_on_row_lock(user_id, start, action, operator_first=True,
                                target="_encrypt_pending")
    assert response.status_code == 401
    assert row(user_id, "mfa_pending_secret_encrypted")[0] is None


# ── verification ──────────────────────────────────────────────────────────────

def test_totp_verification_queued_behind_a_revocation_marks_nothing():
    user_id, email, secret, _ = enrolled_admin()
    client = login(email)
    set_columns(user_id, mfa_last_used_step=None)
    code = pyotp.TOTP(secret).now()
    response = race_on_row_lock(
        user_id, lambda: client.post("/api/mfa/verify", json={"code": code}), "revoke",
        operator_first=True, target="_matching_step", after=True)
    assert response.status_code == 401
    assert row(user_id, "mfa_last_used_step")[0] is None
    with client.session_transaction() as sess:
        assert "mfa_ok" not in sess


def test_recovery_code_queued_behind_a_revocation_is_not_spent():
    user_id, email, _, recovery = enrolled_admin()
    client = login(email)
    before = row(user_id, "mfa_recovery_hashes")[0]
    response = race_on_row_lock(
        user_id, lambda: client.post("/api/mfa/verify", json={"code": recovery[0]}), "revoke",
        operator_first=True, target="checkpw", owner=mfa._bcrypt, after=True, when=bool)
    assert response.status_code == 401
    assert row(user_id, "mfa_recovery_hashes")[0] == before


def test_one_recovery_code_used_twice_at_once_wins_once():
    user_id, email, _, recovery = enrolled_admin()
    first, second = login(email), login(email)
    before = row(user_id, "mfa_recovery_hashes")[0]
    use = lambda c: (lambda: c.post("/api/mfa/verify", json={"code": recovery[0]}))  # noqa: E731
    with Pause("checkpw", thread="a", after=True, when=bool, owner=mfa._bcrypt) as pa:
        # A second patch layered on the first: each pauses only its own thread.
        with Pause("checkpw", thread="b", after=True, when=bool, owner=mfa._bcrypt) as pb:
            a, b = Worker("a", use(first)), Worker("b", use(second))
            a.start()
            b.start()
            pa.wait()
            pb.wait()                     # both matched the same stored hash
            pa.release()
            pb.release()
            results = sorted([a.finish().status_code, b.finish().status_code])
    assert results == [200, 401]
    after = row(user_id, "mfa_recovery_hashes")[0]
    assert after != before and after.count("$2b$") == before.count("$2b$") - 1
