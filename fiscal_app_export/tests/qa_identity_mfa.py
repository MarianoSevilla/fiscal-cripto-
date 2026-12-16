"""MFA, session revocation and owner checks. Run through test_identity_mfa.py."""
import logging
import os
import time
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

import pyotp
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import update

import app as app_module
import mfa
import security_events
from app import app, limiter
from auth import is_owner
from auth_flow import session_identity
from flask import jsonify
from models import User, db

PASSWORD = "synthetic admin passphrase"
midway_hook = None


@app.get("/_test/owner")
def _test_owner():
    before = is_owner()
    if midway_hook is None:
        return jsonify(owner=before)
    midway_hook()
    return jsonify(owner=before, after=is_owner())


@pytest.fixture(autouse=True)
def clean():
    global midway_hook
    midway_hook = None
    limiter.enabled = False
    app.config.update(MFA_ENFORCEMENT=False, OWNER_USER_ID="",
                      MFA_ENCRYPTION_KEY=os.environ["MFA_ENCRYPTION_KEY"])
    with app.app_context():
        db.drop_all()
        db.create_all()
    app.extensions.pop("identity_schema", None)
    yield
    with app.app_context():
        db.session.remove()


def make_user(role="admin", email="admin@example.invalid", google_id=None):
    with app.app_context():
        user = User(email=email, role=role, google_id=google_id, is_active=True,
                    email_verified_at=datetime.utcnow())
        if not google_id:
            user.set_password(PASSWORD)
        db.session.add(user)
        db.session.commit()
        return user.id


def row(user_id, *columns):
    with app.app_context():
        return db.session.execute(
            db.select(*(getattr(User, c) for c in columns)).where(User.id == user_id)
        ).one()


def set_columns(user_id, **values):
    with app.app_context():
        db.session.execute(update(User).where(User.id == user_id).values(**values))
        db.session.commit()


def login(email="admin@example.invalid", password=PASSWORD):
    client = app.test_client()
    response = client.post("/api/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.json
    return client


def google_session(user_id, age=0):
    """The cookie state that auth_google_callback leaves behind."""
    client = app.test_client()
    with app.app_context():
        identity = db.session.get(User, user_id).get_id()
    with client.session_transaction() as sess:
        now = int(time.time())
        sess["_user_id"] = identity
        sess["auth_started_at"] = now - age
        sess["auth_last_activity_at"] = now
    return client


def copy_of(client):
    clone = app.test_client()
    clone.set_cookie("session", client.get_cookie("session").value)
    return clone


def grant_for(user_id):
    with app.app_context():
        return mfa.issue_grant(user_id)


def enrol(client, user_id, password=PASSWORD):
    grant = grant_for(user_id)
    payload = {"grant": grant} if password is None else {"grant": grant, "password": password}
    started = client.post("/api/mfa/enroll/start", json=payload)
    assert started.status_code == 200, started.json
    secret = started.json["secret"]
    done = client.post("/api/mfa/enroll/confirm",
                       json={"grant": grant, "code": pyotp.TOTP(secret).now()})
    assert done.status_code == 200, done.json
    return secret, done.json["recovery_codes"]


def fresh_code(user_id, secret):
    # Tests run inside one 30 s step; forget the spent step between logins.
    set_columns(user_id, mfa_last_used_step=None)
    return pyotp.TOTP(secret).now()


def verify(client, code):
    return client.post("/api/mfa/verify", json={"code": code})


@pytest.fixture
def enrolled():
    user_id = make_user()
    client = login()
    secret, recovery = enrol(client, user_id)
    return user_id, client, secret, recovery


def is_admin_session(client):
    response = client.get("/api/me")
    return bool(response.json["user"] and response.json["user"]["is_admin"])


# ── session revocation ────────────────────────────────────────────────────────

def test_version_zero_keeps_the_historical_signature():
    user_id = make_user(role="user")
    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.get_id() == session_identity(user.id, user.password_hash, None,
                                                 app.config["SECRET_KEY"])


def test_copied_cookie_dies_when_admin_logs_out(enrolled):
    _, client, _, _ = enrolled
    stolen = copy_of(client)
    assert is_admin_session(stolen)
    assert client.post("/api/logout", json={}).status_code == 200
    assert stolen.get("/api/me").json["user"] is None
    assert stolen.get("/api/stats-v2/encuentro").status_code in (302, 401)


def test_copied_google_cookie_dies_on_operator_revocation():
    user_id = make_user(google_id="synthetic-sub")
    client = google_session(user_id)
    stolen = copy_of(client)
    assert is_admin_session(stolen)
    result = app.test_cli_runner().invoke(args=["revoke-sessions", "--user-id", str(user_id)])
    assert result.exit_code == 0, result.output
    assert stolen.get("/api/me").json["user"] is None


def test_logout_all_closes_every_session_of_an_ordinary_user():
    make_user(role="user")
    first, second = login(), login()
    assert first.post("/api/logout-all", json={}).status_code == 200
    assert second.get("/api/me").json["user"] is None


def test_ordinary_logout_does_not_close_other_devices():
    make_user(role="user")
    first, second = login(), login()
    assert first.post("/api/logout", json={}).status_code == 200
    assert second.get("/api/me").json["user"] is not None


def test_password_change_bumps_version():
    user_id = make_user(role="user")
    client = login()
    response = client.post("/api/change-password", json={
        "current_password": PASSWORD, "new_password": "another synthetic phrase"})
    assert response.status_code == 200
    assert row(user_id, "session_version")[0] == 1


def test_password_reset_bumps_version():
    import hashlib
    user_id = make_user(role="user")
    client = login()
    set_columns(user_id, password_reset_token_hash=hashlib.sha256(b"reset-token").hexdigest(),
                password_reset_expires_at=datetime.utcnow() + timedelta(hours=1))
    new = "another synthetic phrase"
    response = app.test_client().post("/api/reset-password", json={
        "token": "reset-token", "password": new, "confirm_password": new})
    assert response.status_code == 200, response.json
    assert row(user_id, "session_version")[0] == 1
    assert client.get("/api/me").json["user"] is None


# ── the gate ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("get", "/api/stats"),
    ("get", "/api/stats-v2/encuentro"),
    ("get", "/api/admin/contactos"),
    ("get", "/api/admin/comunicaciones/campaigns"),
    ("post", "/api/analizar"),
    ("post", "/api/binance/analizar"),
    ("post", "/api/kucoin/analizar"),
    ("post", "/api/bitget/analizar"),
    ("post", "/api/721"),
    ("get", "/api/credits/status"),
    ("post", "/api/logout-all"),
    ("post", "/api/change-password"),
    ("post", "/api/update-profile"),
])
def test_password_alone_reaches_nothing(enrolled, method, path):
    half = login()
    response = getattr(half, method)(path, json={})
    assert response.status_code == 403 and response.json["code"] == "mfa_required"


@pytest.mark.parametrize("path", ["/stats", "/dashboard", "/admin/comunicaciones"])
def test_pages_send_a_half_authenticated_admin_to_mfa(enrolled, path):
    response = login().get(path)
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/mfa?next=")


def test_gate_runs_before_the_credit_hooks():
    hooks = app.before_request_funcs[None]
    names = [f.__name__ for f in hooks]
    assert names.index("gate_request") < names.index("_require_authorized_credit_run")


def test_me_discloses_nothing_before_the_second_factor(enrolled):
    assert login().get("/api/me").json == {"user": None, "mfa_required": True}


def test_totp_unlocks_the_session(enrolled):
    user_id, _, secret, _ = enrolled
    client = login()
    response = verify(client, fresh_code(user_id, secret))
    assert response.status_code == 200
    assert is_admin_session(client)


def test_google_login_does_not_bypass_mfa():
    user_id = make_user(google_id="synthetic-sub")
    client = google_session(user_id)
    enrol(client, user_id, password=None)
    other = google_session(user_id)
    assert other.get("/api/me").json == {"user": None, "mfa_required": True}


def test_password_reset_does_not_bypass_or_remove_mfa(enrolled):
    import hashlib
    user_id, _, _, _ = enrolled
    set_columns(user_id, password_reset_token_hash=hashlib.sha256(b"reset-token").hexdigest(),
                password_reset_expires_at=datetime.utcnow() + timedelta(hours=1))
    new = "attacker chosen passphrase"
    assert app.test_client().post("/api/reset-password", json={
        "token": "reset-token", "password": new, "confirm_password": new}).status_code == 200
    client = login(password=new)
    assert client.get("/api/me").json == {"user": None, "mfa_required": True}
    assert row(user_id, "mfa_enabled_at")[0] is not None


def test_logout_of_a_half_session_does_not_evict_the_real_admin(enrolled):
    _, client, _, _ = enrolled
    assert login().post("/api/logout", json={}).status_code == 200
    assert is_admin_session(client)


def test_marker_from_one_login_is_useless_in_another(enrolled):
    _, client, _, _ = enrolled
    with client.session_transaction() as sess:
        marker = sess["mfa_ok"]
    other = login()
    with other.session_transaction() as sess:
        sess["auth_started_at"] -= 5
        sess["mfa_ok"] = marker
    assert other.get("/api/me").json == {"user": None, "mfa_required": True}


def test_session_key_alone_cannot_mint_the_marker(enrolled):
    import hashlib, hmac
    user_id, _, _, _ = enrolled
    client = login()
    with app.app_context():
        user = db.session.get(User, user_id)
        identity, enabled = user.get_id(), user.mfa_enabled_at
    with client.session_transaction() as sess:
        key = hmac.new(app.config["SECRET_KEY"].encode(), b"mfa-session-marker-v1", hashlib.sha256).digest()
        message = f"{identity}\0{enabled.isoformat()}\0{sess['auth_started_at']}"
        sess["mfa_ok"] = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
    assert client.get("/api/me").json == {"user": None, "mfa_required": True}


@pytest.mark.parametrize("bad_key", ["", "not-a-fernet-key"])
def test_unusable_encryption_key_fails_closed(enrolled, bad_key):
    _, client, _, _ = enrolled
    app.config["MFA_ENCRYPTION_KEY"] = bad_key
    assert client.get("/api/me").json == {"user": None, "mfa_required": True}
    assert verify(client, "000000").status_code == 503


def test_encryption_key_must_differ_from_session_key():
    original = app.config["SECRET_KEY"]
    shared = Fernet.generate_key().decode()
    with app.app_context():
        try:
            app.config.update(SECRET_KEY=shared, MFA_ENCRYPTION_KEY=shared)
            with pytest.raises(mfa.MfaUnavailable):
                mfa._key()
        finally:
            app.config["SECRET_KEY"] = original


# ── enforcement flag ──────────────────────────────────────────────────────────

def test_unenrolled_admin_keeps_access_while_enforcement_is_off():
    make_user()
    assert is_admin_session(login())


def test_unenrolled_admin_is_blocked_once_enforcement_is_on():
    make_user()
    client = login()
    app.config["MFA_ENFORCEMENT"] = True
    assert client.get("/api/me").json == {"user": None, "mfa_required": True}


@pytest.mark.parametrize("role", ["user", "fiscal_advisor"])
def test_enforcement_does_not_touch_other_roles(role):
    make_user(role=role)
    app.config["MFA_ENFORCEMENT"] = True
    assert login().get("/api/me").json["user"] is not None


@pytest.mark.parametrize("role", ["user", "fiscal_advisor"])
@pytest.mark.parametrize("method,path", [
    ("get", "/mfa"), ("get", "/api/mfa/status"), ("post", "/api/mfa/verify"),
    ("post", "/api/mfa/enroll/start"), ("post", "/api/mfa/enroll/confirm"),
])
def test_mfa_routes_do_not_exist_for_non_admins(role, method, path):
    make_user(role=role)
    assert getattr(login(), method)(path, json={}).status_code == 404


def test_cross_origin_mfa_write_is_rejected(enrolled):
    response = login().post("/api/mfa/verify", json={"code": "000000"},
                            headers={"Origin": "https://attacker.invalid"})
    assert response.status_code == 403


# ── enrolment ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("grant", [None, "", "x" * 32, 12345])
def test_enrolment_needs_an_operator_code(grant):
    user_id = make_user()
    grant_for(user_id)
    response = login().post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
    assert response.status_code == 401
    assert row(user_id, "mfa_pending_secret_encrypted")[0] is None


def test_expired_operator_code_is_rejected():
    user_id = make_user()
    grant = grant_for(user_id)
    set_columns(user_id, mfa_grant_expires_at=datetime.utcnow() - timedelta(seconds=2))
    response = login().post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
    assert response.status_code == 401


@pytest.mark.parametrize("password", [None, "", "wrong passphrase here"])
def test_enrolment_needs_reauthentication(password):
    user_id = make_user()
    response = login().post("/api/mfa/enroll/start",
                            json={"grant": grant_for(user_id), "password": password or ""})
    assert response.status_code == 401


def test_google_enrolment_needs_a_recent_login():
    user_id = make_user(google_id="synthetic-sub")
    grant = grant_for(user_id)
    stale = google_session(user_id, age=mfa.FRESH_LOGIN_SECONDS + 5)
    assert stale.post("/api/mfa/enroll/start", json={"grant": grant}).status_code == 401
    fresh = google_session(user_id)
    assert fresh.post("/api/mfa/enroll/start", json={"grant": grant}).status_code == 200


def test_pending_enrolment_cannot_be_confirmed_without_the_operator_code():
    user_id = make_user()
    client = login()
    grant = grant_for(user_id)
    secret = client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD}).json["secret"]
    response = client.post("/api/mfa/enroll/confirm", json={"code": pyotp.TOTP(secret).now()})
    assert response.status_code == 401
    assert row(user_id, "mfa_enabled_at")[0] is None


def test_wrong_first_code_does_not_activate():
    user_id = make_user()
    client = login()
    grant = grant_for(user_id)
    client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
    response = client.post("/api/mfa/enroll/confirm", json={"grant": grant, "code": "abcdef"})
    assert response.status_code == 401
    assert row(user_id, "mfa_enabled_at")[0] is None


def test_operator_code_is_single_use():
    user_id = make_user()
    client = login()
    grant = grant_for(user_id)
    secret = client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD}).json["secret"]
    assert client.post("/api/mfa/enroll/confirm",
                       json={"grant": grant, "code": pyotp.TOTP(secret).now()}).status_code == 200
    again = client.post("/api/mfa/enroll/start", json={
        "grant": grant, "password": PASSWORD, "code": fresh_code(user_id, secret)})
    assert again.status_code == 401


def test_activation_revokes_cookies_issued_before_it():
    user_id = make_user()
    client = login()
    stolen = copy_of(client)
    enrol(client, user_id)
    assert is_admin_session(client)
    assert stolen.get("/api/me").json["user"] is None


def test_operator_code_is_only_issued_to_active_admins():
    user_id = make_user(role="user")
    result = app.test_cli_runner().invoke(args=["mfa-issue-code", "--user-id", str(user_id)])
    assert result.exit_code != 0
    assert row(user_id, "mfa_grant_hash")[0] is None


# ── replacement, recovery, reset ──────────────────────────────────────────────

def test_stolen_verified_session_cannot_replace_the_factor(enrolled):
    user_id, client, _, _ = enrolled
    before = row(user_id, "mfa_secret_encrypted")[0]
    stolen = copy_of(client)
    response = stolen.post("/api/mfa/enroll/start", json={"password": PASSWORD})
    assert response.status_code == 401
    assert row(user_id, "mfa_secret_encrypted", "mfa_pending_secret_encrypted") == (before, None)


@pytest.mark.parametrize("code", [None, "", "abcdef"])
def test_replacement_needs_the_current_device(enrolled, code):
    user_id, client, _, _ = enrolled
    response = client.post("/api/mfa/enroll/start", json={
        "grant": grant_for(user_id), "password": PASSWORD, "code": code or ""})
    assert response.status_code == 401
    assert row(user_id, "mfa_pending_secret_encrypted")[0] is None


def test_recovery_code_cannot_authorise_a_replacement(enrolled):
    user_id, client, _, recovery = enrolled
    response = client.post("/api/mfa/enroll/start", json={
        "grant": grant_for(user_id), "password": PASSWORD, "code": recovery[0]})
    assert response.status_code == 401


def test_replacement_with_all_three_proofs(enrolled):
    user_id, client, old_secret, _ = enrolled
    grant = grant_for(user_id)
    started = client.post("/api/mfa/enroll/start", json={
        "grant": grant, "password": PASSWORD, "code": fresh_code(user_id, old_secret)})
    assert started.status_code == 200
    new_secret = started.json["secret"]
    assert client.post("/api/mfa/enroll/confirm", json={
        "grant": grant, "code": pyotp.TOTP(new_secret).now()}).status_code == 200
    assert verify(login(), fresh_code(user_id, old_secret)).status_code == 401
    assert verify(login(), fresh_code(user_id, new_secret)).status_code == 200


def test_there_is_no_web_route_to_remove_mfa():
    rules = {r.rule for r in app.url_map.iter_rules() if "mfa" in r.rule}
    assert rules == {"/mfa", "/api/mfa/status", "/api/mfa/verify",
                     "/api/mfa/enroll/start", "/api/mfa/enroll/confirm"}


def test_operator_reset_removes_factor_and_revokes_sessions(enrolled):
    user_id, client, _, _ = enrolled
    result = app.test_cli_runner().invoke(args=["mfa-reset", "--user-id", str(user_id)])
    assert result.exit_code == 0, result.output
    assert client.get("/api/me").json["user"] is None
    assert tuple(row(user_id, "mfa_secret_encrypted", "mfa_enabled_at", "mfa_recovery_hashes")) == (None, None, None)


def test_recovery_code_works_once(enrolled):
    _, _, _, recovery = enrolled
    assert verify(login(), recovery[0]).status_code == 200
    assert verify(login(), recovery[0]).status_code == 401
    assert verify(login(), recovery[1].lower().replace("-", "")).status_code == 200


def test_totp_code_cannot_be_replayed(enrolled):
    user_id, _, secret, _ = enrolled
    code = fresh_code(user_id, secret)
    assert verify(login(), code).status_code == 200
    assert verify(login(), code).status_code == 401


# ── storage ───────────────────────────────────────────────────────────────────

def test_secret_is_encrypted_and_recovery_codes_are_hashed(enrolled):
    user_id, _, secret, recovery = enrolled
    stored, hashes = row(user_id, "mfa_secret_encrypted", "mfa_recovery_hashes")
    assert secret not in stored
    assert Fernet(app.config["MFA_ENCRYPTION_KEY"].encode()).decrypt(stored.encode()) == f"{user_id}:{secret}".encode()
    assert hashes.count("$2b$") == mfa.RECOVERY_CODE_COUNT
    for code in recovery:
        assert code not in hashes and code.replace("-", "") not in hashes


def test_operator_code_is_stored_hashed():
    user_id = make_user()
    grant = grant_for(user_id)
    assert grant != row(user_id, "mfa_grant_hash")[0]


def test_ciphertext_copied_to_another_account_is_useless(enrolled):
    user_id, _, secret, _ = enrolled
    other = make_user(email="second@example.invalid")
    stored, enabled = row(user_id, "mfa_secret_encrypted", "mfa_enabled_at")
    set_columns(other, mfa_secret_encrypted=stored, mfa_enabled_at=enabled)
    assert verify(login("second@example.invalid"), pyotp.TOTP(secret).now()).status_code == 401


# ── attempt limiter ───────────────────────────────────────────────────────────

def test_lockout_is_persistent_and_expires(enrolled):
    user_id, _, secret, _ = enrolled
    client = login()
    for _ in range(mfa.MAX_FAILURES):
        assert verify(client, "abcdef").status_code == 401
    assert verify(client, fresh_code(user_id, secret)).status_code == 429
    # What a restart discards: rate-limiter memory and in-process caches.
    limiter.reset()
    app.extensions.pop("identity_schema", None)
    with app.app_context():
        db.engine.dispose()
    assert verify(login(), fresh_code(user_id, secret)).status_code == 429
    set_columns(user_id, mfa_locked_until=datetime.utcnow() - timedelta(seconds=2))
    assert verify(login(), fresh_code(user_id, secret)).status_code == 200


def test_guessing_the_operator_code_locks_too():
    user_id = make_user()
    grant = grant_for(user_id)
    client = login()
    for _ in range(mfa.MAX_FAILURES):
        client.post("/api/mfa/enroll/start", json={"grant": "x" * 32, "password": PASSWORD})
    response = client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
    assert response.status_code == 429


# ── before the migration is applied ───────────────────────────────────────────

@pytest.mark.parametrize("enforced", [False, True])
def test_without_identity_columns(enforced):
    make_user()
    client = login()
    app.config["MFA_ENFORCEMENT"] = enforced
    with patch.object(app_module, "identity_schema_ready", lambda: False), \
         patch.object(mfa, "identity_schema_ready", lambda: False), \
         patch("models.identity_schema_ready", lambda: False):
        response = client.get("/api/me")
        if enforced:
            assert response.json == {"user": None, "mfa_required": True}
        else:
            assert response.json["user"]["is_admin"]


# ── owner ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def owner(enrolled):
    user_id, client, _, _ = enrolled
    app.config["OWNER_USER_ID"] = str(user_id)
    return user_id, client


def owns(client):
    response = client.get("/_test/owner")
    return response.status_code == 200 and response.json["owner"] is True


def test_owner_with_valid_mfa(owner):
    assert owns(owner[1])


@pytest.mark.parametrize("configured", ["", None, "abc", " 1", "1.0", "-1", "999999", "١"])
def test_bad_or_foreign_owner_id(owner, configured):
    app.config["OWNER_USER_ID"] = configured
    assert not owns(owner[1])


@pytest.mark.parametrize("change", [
    {"role": "user"}, {"role": "fiscal_advisor"}, {"is_active": False},
    {"email_verified_at": None}, {"owner_suspended_at": datetime.utcnow()},
    {"mfa_enabled_at": None}, {"mfa_secret_encrypted": None}, {"session_version": 99},
])
def test_owner_conditions_are_all_required(owner, change):
    user_id, client = owner
    set_columns(user_id, **change)
    assert not owns(client)


@pytest.mark.parametrize("enforced", [False, True])
def test_owner_always_needs_mfa_even_unenrolled(enforced):
    user_id = make_user()
    client = login()
    app.config.update(OWNER_USER_ID=str(user_id), MFA_ENFORCEMENT=enforced)
    assert not owns(client)


def test_another_admin_with_mfa_is_not_owner(owner):
    second = make_user(email="second@example.invalid")
    client = login("second@example.invalid")
    enrol(client, second)
    assert is_admin_session(client)
    assert not owns(client)


def test_suspension_applies_to_the_next_request_and_revokes(owner):
    user_id, client = owner
    result = app.test_cli_runner().invoke(args=["owner-suspend", "--user-id", str(user_id)])
    assert result.exit_code == 0, result.output
    assert client.get("/api/me").json["user"] is None


@pytest.mark.parametrize("change", [
    {"owner_suspended_at": datetime.utcnow()}, {"session_version": 99}, {"is_active": False},
])
def test_change_during_a_request_is_seen_by_the_next_check(owner, change):
    global midway_hook
    user_id, client = owner

    def change_elsewhere():
        db.session.rollback()
        with db.engine.begin() as conn:
            conn.execute(update(User).where(User.id == user_id).values(**change))

    midway_hook = change_elsewhere
    assert client.get("/_test/owner").json == {"owner": True, "after": False}


def test_reactivation_does_not_resurrect_old_sessions(owner):
    user_id, client = owner
    runner = app.test_cli_runner()
    runner.invoke(args=["owner-suspend", "--user-id", str(user_id)])
    runner.invoke(args=["owner-reactivate", "--user-id", str(user_id)])
    assert not owns(client)


def test_owner_check_fails_closed_on_database_error(owner):
    with patch.object(mfa, "session_is_verified", side_effect=RuntimeError("boom")), \
         patch.object(mfa, "access_blocked", return_value=False):
        assert not owns(owner[1])


# ── events ────────────────────────────────────────────────────────────────────

def test_events_are_recorded_without_sensitive_data():
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    security_events.logger.addHandler(handler)
    try:
        user_id = make_user()
        client = login()
        grant = grant_for(user_id)
        started = client.post("/api/mfa/enroll/start", json={"grant": grant, "password": PASSWORD})
        secret = started.json["secret"]
        code = pyotp.TOTP(secret).now()
        recovery = client.post("/api/mfa/enroll/confirm",
                               json={"grant": grant, "code": code}).json["recovery_codes"]
        half = login()
        half.get("/api/stats")
        verify(half, "abcdef")
        assert verify(half, recovery[0]).status_code == 200
        app.test_cli_runner().invoke(args=["owner-suspend", "--user-id", str(user_id)])
        app.test_cli_runner().invoke(args=["mfa-reset", "--user-id", str(user_id)])
        client = login()
        client.post("/api/change-password", json={
            "current_password": PASSWORD, "new_password": "another synthetic phrase"})
    finally:
        security_events.logger.removeHandler(handler)
    log = stream.getvalue()
    for event in ("mfa_grant_issued", "mfa_enrolled", "privileged_access_denied", "mfa_failed",
                  "mfa_recovery_used", "owner_suspended", "mfa_reset", "password_changed"):
        assert f'"security_event": "{event}"' in log, event
    for sensitive in (PASSWORD, "another synthetic phrase", secret, code, grant, *recovery,
                      "admin@example.invalid", "@"):
        assert sensitive not in log


def test_role_denial_is_recorded():
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    security_events.logger.addHandler(handler)
    try:
        make_user(role="user")
        assert login().get("/api/stats").status_code == 403
    finally:
        security_events.logger.removeHandler(handler)
    assert '"outcome": "role"' in stream.getvalue()


def test_event_vocabulary_is_closed():
    with pytest.raises(ValueError):
        security_events.log_event("anything", "ok")


# ── ADMIN_EMAILS grants nothing ───────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "/api/stats", "/api/stats-v2/encuentro", "/api/admin/contactos",
    "/api/admin/comunicaciones/campaigns",
])
@pytest.mark.parametrize("role", ["user", "fiscal_advisor"])
def test_listed_email_without_admin_role_is_denied(role, path):
    import auth
    make_user(role=role, email="listed@example.invalid")
    with patch.object(auth, "ADMIN_EMAILS", frozenset({"listed@example.invalid"})):
        client = login("listed@example.invalid")
        assert client.get("/api/me").json["user"]["is_admin"] is False
        assert client.get(path).status_code in (403, 404)


def test_listed_email_does_not_grant_advisor_access():
    import auth
    make_user(role="user", email="listed@example.invalid")
    with patch.object(auth, "ADMIN_EMAILS", frozenset({"listed@example.invalid"})):
        client = login("listed@example.invalid")
        assert client.get("/api/me").json["user"]["is_fiscal_advisor"] is False


def test_advisor_email_list_is_unchanged():
    import auth
    make_user(role="user", email="advisor@example.invalid")
    with patch.object(auth, "FISCAL_ADVISOR_EMAILS", frozenset({"advisor@example.invalid"})):
        assert login("advisor@example.invalid").get("/api/me").json["user"]["is_fiscal_advisor"] is True


# ── processing limits: no privilege exemption ─────────────────────────────────

@pytest.mark.parametrize("path,allowed", [
    ("/api/analizar", 3), ("/api/binance/analizar", 3),
    ("/api/kucoin/analizar", 3), ("/api/bitget/analizar", 3),
    ("/api/fifo/diagnostico-pdf", 20), ("/api/binance/diagnostico-pdf", 20),
])
@pytest.mark.parametrize("who", ["user", "admin", "owner"])
def test_same_processing_limit_for_user_admin_and_owner(path, allowed, who):
    user_id = make_user(role="user" if who == "user" else "admin")
    client = login()
    if who == "owner":
        enrol(client, user_id)
        app.config["OWNER_USER_ID"] = str(user_id)
        assert owns(client)
    limiter.enabled = True
    limiter.reset()
    try:
        codes = [client.post(path, data={}).status_code for _ in range(allowed + 1)]
    finally:
        limiter.enabled = False
        limiter.reset()
    assert 429 not in codes[:allowed], codes
    assert codes[-1] == 429, codes


def test_modelo_721_exemption_is_untouched():
    make_user()
    client = login()
    limiter.enabled = True
    limiter.reset()
    try:
        codes = [client.post("/api/721", data={}).status_code for _ in range(5)]
    finally:
        limiter.enabled = False
        limiter.reset()
    assert 429 not in codes, codes
