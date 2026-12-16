"""PR1 identity/MFA on real PostgreSQL 18: concurrency and migration rollback.

Runs in the GitHub Actions postgres:18 service, or locally against a disposable
cluster started by a wrapper (docs/security/MFA_OPERATOR_RUNBOOK.md, "QA local").

Safety rules of this script:
  * every database and role has a unique per-run name; if one already exists
    the run aborts WITHOUT dropping anything;
  * every object it creates carries a COMMENT with the run id, and cleanup
    drops only objects in this run's own list whose COMMENT still matches;
  * the cluster identity (system_identifier, data_directory, port, version) is
    pinned at start - and must equal PG18_EXPECTED_SYSTEM_IDENTIFIER outside
    GitHub Actions - and is re-verified before every destructive operation;
  * DATABASE_URL, PG*, Railway and provider variables are refused;
  * the application always runs as a restricted runtime LOGIN with the
    reviewed table grants (sec5_priv_runtime_acl); only migrations run as the
    owner, as in production.

1. Concurrency (tests/qa_identity_mfa_pg18_cases.py): real Flask app, one
   connection per thread, real row locks. Operator revocation, owner
   suspension, MFA reset and operator-code reissue race enrolment start,
   enrolment confirmation and MFA verification, in both lock orders.
2. Rollback d6e7f8a9b0c1 -> c5d6e7f8a9b0 -> d6e7f8a9b0c1, each step in a fresh
   process (== restart), with the startup gate run by the restricted login.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql

DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DIR))

HOST = "127.0.0.1"
OWNER = "postgres"
HEAD = "d6e7f8a9b0c1"
PRE_IDENTITY_HEAD = "c5d6e7f8a9b0"
RUN_ID = secrets.token_hex(6)
MARKER = f"identity-mfa-pg18 run {RUN_ID}"
CASES_DB = f"idmfa_cases_{RUN_ID}"
ROLLBACK_DB = f"idmfa_rollback_{RUN_ID}"
RUNTIME_ROLE = f"idmfa_rt_{RUN_ID}"
RUNTIME_PASSWORD = secrets.token_hex(24)
IDENTITY_USER_COLUMNS = {
    "session_version", "mfa_secret_encrypted", "mfa_pending_secret_encrypted",
    "mfa_enabled_at", "mfa_last_used_step", "mfa_recovery_hashes", "mfa_grant_hash",
    "mfa_grant_expires_at", "mfa_failed_count", "mfa_locked_until", "owner_suspended_at",
}
FORBIDDEN_ENV = (
    "DATABASE_URL", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "PAYPAL_CLIENT_SECRET",
    "PAYPAL_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "RESEND_API_KEY", "MFA_ENCRYPTION_KEY",
    "STRIPE_CREDITS_LIVE_SECRET", "STRIPE_CREDITS_TEST_SECRET",
)
ALLOWED_PG_ENV = {"PG18_TEST_PORT", "PG18_TEST_PASSWORD", "PG18_EXPECTED_SYSTEM_IDENTIFIER"}

_created_dbs: list[str] = []
_created_roles: list[str] = []
_cluster: tuple | None = None


class Abort(RuntimeError):
    """Stop without touching anything this run did not create."""


def _port() -> int:
    raw = os.environ.get("PG18_TEST_PORT", "5432")
    if not raw.isdigit() or not 1024 <= int(raw) <= 65535:
        raise Abort("PG18_TEST_PORT must be a TCP port number")
    return int(raw)


PORT = _port()
OWNER_PASSWORD = os.environ.get("PG18_TEST_PASSWORD", "ci-only-test-password")


def _guard() -> None:
    if (os.environ.get("FLASK_ENV") != "testing"
            or os.environ.get("IDENTITY_MFA_PG18") != "1"
            or any(k.startswith("RAILWAY_") for k in os.environ)
            or any(os.environ.get(k) for k in FORBIDDEN_ENV)
            or any(k.startswith("PG") and k not in ALLOWED_PG_ENV for k in os.environ)):
        raise Abort("identity MFA PG18: requires FLASK_ENV=testing, IDENTITY_MFA_PG18=1 and "
                    "no DATABASE_URL, PG*, Railway or provider variables")
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            and not os.environ.get("PG18_EXPECTED_SYSTEM_IDENTIFIER", "").isdigit()):
        raise Abort("outside GitHub Actions PG18_EXPECTED_SYSTEM_IDENTIFIER is required")


def _connect(dbname: str, user: str = OWNER, password: str | None = None):
    _guard()
    return psycopg2.connect(host=HOST, port=PORT, user=user,
                            password=OWNER_PASSWORD if password is None else password,
                            dbname=dbname, connect_timeout=5)


def _identity(cur) -> tuple:
    cur.execute("SELECT (SELECT system_identifier::text FROM pg_control_system()), "
                "current_setting('data_directory'), current_setting('port')::int, "
                "current_setting('server_version_num')::int")
    return cur.fetchone()


def _pin_cluster() -> None:
    global _cluster
    with _connect("postgres") as conn, conn.cursor() as cur:
        ident = _identity(cur)
    sysid, _data, port, version = ident
    if not 180000 <= version < 190000:
        raise Abort(f"PostgreSQL 18 required, got {version}")
    if port != PORT:
        raise Abort(f"connected server reports port {port}, expected {PORT}")
    expected = os.environ.get("PG18_EXPECTED_SYSTEM_IDENTIFIER")
    if expected and expected != sysid:
        raise Abort("cluster system_identifier does not match the expected disposable cluster")
    _cluster = ident
    print(f"CLUSTER_PINNED system_identifier={sysid} port={port} version={version} run={RUN_ID}")


def _verify_cluster(cur) -> None:
    """Before every destructive operation: still the very same cluster."""
    if _cluster is None or _identity(cur) != _cluster:
        raise Abort("cluster identity changed or was never pinned; refusing destructive operation")


def _exists(cur, kind: str, name: str) -> bool:
    query = ("SELECT 1 FROM pg_database WHERE datname = %s" if kind == "db"
             else "SELECT 1 FROM pg_roles WHERE rolname = %s")
    cur.execute(query, (name,))
    return cur.fetchone() is not None


def _create_database(name: str) -> None:
    conn = _connect("postgres")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            _verify_cluster(cur)
            if _exists(cur, "db", name):
                raise Abort(f"database {name} already exists; not touching it")
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            _created_dbs.append(name)
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(name), sql.Literal(MARKER)))
    finally:
        conn.close()


def _create_runtime_role() -> None:
    conn = _connect("postgres")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            _verify_cluster(cur)
            if _exists(cur, "role", RUNTIME_ROLE):
                raise Abort(f"role {RUNTIME_ROLE} already exists; not touching it")
            cur.execute(sql.SQL(
                "CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOINHERIT PASSWORD {}"
            ).format(sql.Identifier(RUNTIME_ROLE), sql.Literal(RUNTIME_PASSWORD)))
            _created_roles.append(RUNTIME_ROLE)
            cur.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(
                sql.Identifier(RUNTIME_ROLE), sql.Literal(MARKER)))
    finally:
        conn.close()


def _grant_runtime(dbname: str) -> None:
    # The reviewed table list; importing the app here would need its settings.
    from sec5_priv_runtime_acl import EXPECTED_ORM_TABLES, grant_existing_runtime_acl
    tables = set(EXPECTED_ORM_TABLES)
    with _connect(dbname) as conn, conn.cursor() as cur:
        _verify_cluster(cur)
        summary = grant_existing_runtime_acl(cur, login=RUNTIME_ROLE, model_tables=tables)
    assert summary["future_grants"] is False and summary["alembic_readonly"], summary


def _cleanup() -> list[str]:
    """Drop only what this run created and still carries this run's marker."""
    problems = []
    if _cluster is None or not (_created_dbs or _created_roles):
        return problems
    conn = _connect("postgres")
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            _verify_cluster(cur)
            for name in list(_created_dbs):
                cur.execute("SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                            "WHERE datname = %s", (name,))
                row = cur.fetchone()
                if row is None:
                    _created_dbs.remove(name)
                elif row[0] != MARKER:
                    problems.append(f"database {name} lost its run marker; left in place")
                else:
                    cur.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
                    _created_dbs.remove(name)
            for name in list(_created_roles):
                cur.execute("SELECT shobj_description(oid, 'pg_authid') FROM pg_roles "
                            "WHERE rolname = %s", (name,))
                row = cur.fetchone()
                if row is None:
                    _created_roles.remove(name)
                elif row[0] != MARKER:
                    problems.append(f"role {name} lost its run marker; left in place")
                else:
                    cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
                    _created_roles.remove(name)
    finally:
        conn.close()
    return problems


# ── subprocesses: fresh interpreter == service restart ───────────────────────

def _env(dbname: str, *, as_owner: bool, flask_env: str = "testing", **extra: str) -> dict:
    from cryptography.fernet import Fernet
    user, password = (OWNER, OWNER_PASSWORD) if as_owner else (RUNTIME_ROLE, RUNTIME_PASSWORD)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "FLASK_ENV": flask_env,
        "SECRET_KEY": "PG18-MFA-TEST-ONLY-NEVER-PRODUCTION-1234",
        "MFA_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "DATABASE_URL": f"postgresql+psycopg2://{user}:{password}@{HOST}:{PORT}/{dbname}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "MPLCONFIGDIR": str(Path(os.environ.get("TMPDIR", "/tmp")) / f"mpl-{RUN_ID}"),
        "ADMIN_EMAILS": "", "FISCAL_ADVISOR_EMAILS": "",
        "PROCESSING_ERROR_EMAILS_ENABLED": "false",
        "RESEND_API_KEY": "", "GOOGLE_CLIENT_ID": "", "GOOGLE_CLIENT_SECRET": "",
    }
    env.update(extra)
    return env


def _run(dbname: str, args: list[str], *, as_owner: bool = False, flask_env: str = "testing",
         **extra: str) -> str:
    proc = subprocess.run([sys.executable, *args], cwd=DIR,
                          env=_env(dbname, as_owner=as_owner, flask_env=flask_env, **extra),
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=900, check=False)
    output = proc.stdout.replace(RUNTIME_PASSWORD, "[redacted]").replace(OWNER_PASSWORD, "[redacted]")
    if proc.returncode != 0:
        raise AssertionError(f"database={dbname} rc={proc.returncode}\n" + output[-8000:])
    return output


def _script(dbname: str, code: str, **kwargs) -> str:
    return _run(dbname, ["-c", code], **kwargs)


def _version(dbname: str) -> str:
    with _connect(dbname) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        rows = cur.fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


def _user_columns(dbname: str) -> set[str]:
    with _connect(dbname) as conn, conn.cursor() as cur:
        cur.execute("SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name='users'")
        return {r[0] for r in cur.fetchall()}


def _migrate(dbname: str, action: str, revision: str) -> None:
    # Downgrade destroys columns: re-verify the cluster first.
    with _connect("postgres") as conn, conn.cursor() as cur:
        _verify_cluster(cur)
    assert dbname in _created_dbs
    _script(dbname, f"from app import app\nfrom flask_migrate import {action}\n"
                    f"with app.app_context():\n    {action}(revision={revision!r})\n",
            as_owner=True, flask_env="production")


RESTRICTED_LOGIN_CHECK = """
from app import app, db
with app.app_context():
    row = db.session.execute(db.text(
        "SELECT r.rolsuper, r.rolbypassrls, r.rolcreatedb, r.rolcreaterole, "
        "has_schema_privilege('public','CREATE'), current_user = session_user "
        "FROM pg_roles r WHERE r.rolname = current_user")).one()
    assert tuple(row) == (False, False, False, False, False, True), row
print("RESTRICTED_LOGIN_OK")
"""


def concurrency() -> None:
    _create_database(CASES_DB)
    _script(CASES_DB, "from bootstrap_db import main; main()", as_owner=True, flask_env="production")
    assert _version(CASES_DB) == HEAD
    _grant_runtime(CASES_DB)
    assert "RESTRICTED_LOGIN_OK" in _script(CASES_DB, RESTRICTED_LOGIN_CHECK)
    out = _run(CASES_DB, ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--disable-warnings",
                          "-rA", "tests/qa_identity_mfa_pg18_cases.py"],
               IDENTITY_MFA_PG18_WORKER=CASES_DB, IDENTITY_MFA_PG18_ROLE=RUNTIME_ROLE)
    print(out[-6000:])


ROLLBACK_SEED = """
import json
from datetime import datetime
from app import app
from models import db, User
with app.app_context():
    admin = User(email="rollback-admin@pg18.example.invalid", role="admin", is_active=True,
                 email_verified_at=datetime.utcnow())
    admin.set_password("synthetic rollback passphrase")
    user = User(email="rollback-user@pg18.example.invalid", role="user", is_active=True,
                email_verified_at=datetime.utcnow())
    user.set_password("synthetic rollback passphrase")
    db.session.add_all([admin, user]); db.session.commit()
    db.session.execute(db.update(User).where(User.id == admin.id).values(
        session_version=3, mfa_enabled_at=datetime.utcnow(), mfa_secret_encrypted="synthetic",
        mfa_recovery_hashes="[]"))
    db.session.commit()
    db.session.expire_all()
    identities = {"admin": db.session.get(User, admin.id).get_id(),
                  "user": db.session.get(User, user.id).get_id()}
    print("IDENTITY=" + json.dumps(identities))
"""

PRE_IDENTITY_CHECK = """
import json, os
import app as app_module
from app import app
from models import identity_schema_ready
identities = json.loads(os.environ["OLD_IDENTITIES"])
with app.app_context():
    assert not identity_schema_ready()
with app.test_request_context():
    # A cookie carrying a revoked version (3) must not come back to life.
    assert app_module.load_user(identities["admin"]) is None
    # Version-0 cookies keep the historical stamp.
    assert app_module.load_user(identities["user"]) is not None
app.config["MFA_ENFORCEMENT"] = os.environ["ENFORCE"] == "1"
c = app.test_client()
r = c.post("/api/login", json={"email": "rollback-user@pg18.example.invalid",
                               "password": "synthetic rollback passphrase"})
assert r.status_code == 200, r.json
assert c.get("/api/me").json["user"]["is_admin"] is False
a = app.test_client()
r = a.post("/api/login", json={"email": "rollback-admin@pg18.example.invalid",
                               "password": "synthetic rollback passphrase"})
assert r.status_code == 200, r.json
me = a.get("/api/me").json
if os.environ["ENFORCE"] == "1":
    assert me == {"user": None, "mfa_required": True}, me
else:
    assert me["user"]["is_admin"] is True, me
assert a.get("/api/mfa/status").status_code == 503
print("PRE_IDENTITY_OK")
"""

POST_UPGRADE_CHECK = """
from app import app
from models import db, User, identity_schema_ready
with app.app_context():
    assert identity_schema_ready()
    admin = User.query.filter_by(email="rollback-admin@pg18.example.invalid").one()
    row = db.session.execute(db.select(User.session_version, User.mfa_enabled_at,
                             User.mfa_secret_encrypted).where(User.id == admin.id)).one()
    # The downgrade dropped the MFA state (documented): defaults come back.
    assert tuple(row) == (0, None, None), row
app.config["MFA_ENFORCEMENT"] = True
a = app.test_client()
r = a.post("/api/login", json={"email": "rollback-admin@pg18.example.invalid",
                               "password": "synthetic rollback passphrase"})
assert r.status_code == 200
# Unenrolled admin with enforcement on: no privileged access until enrolment.
assert a.get("/api/me").json == {"user": None, "mfa_required": True}
print("POST_UPGRADE_OK")
"""

ROTATED_KEY_CHECK = """
import json, os
import app as app_module
from app import app
identities = json.loads(os.environ["OLD_IDENTITIES"])
with app.test_request_context():
    # After SECRET_KEY rotation no cookie issued before the downgrade is valid,
    # including version-0 ones that a revocation had already killed.
    assert app_module.load_user(identities["admin"]) is None
    assert app_module.load_user(identities["user"]) is None
print("ROTATED_KEY_OK")
"""

STARTUP = "from startup_schema_gate import main; main()"


def rollback() -> None:
    _create_database(ROLLBACK_DB)
    _script(ROLLBACK_DB, "from bootstrap_db import main; main()", as_owner=True, flask_env="production")
    assert _version(ROLLBACK_DB) == HEAD
    assert IDENTITY_USER_COLUMNS <= _user_columns(ROLLBACK_DB)
    _grant_runtime(ROLLBACK_DB)
    assert "RESTRICTED_LOGIN_OK" in _script(ROLLBACK_DB, RESTRICTED_LOGIN_CHECK)
    out = _script(ROLLBACK_DB, ROLLBACK_SEED)
    identities = next(l for l in out.splitlines() if l.startswith("IDENTITY="))[len("IDENTITY="):]
    json.loads(identities)

    _migrate(ROLLBACK_DB, "downgrade", PRE_IDENTITY_HEAD)
    assert _version(ROLLBACK_DB) == PRE_IDENTITY_HEAD
    assert not (IDENTITY_USER_COLUMNS & _user_columns(ROLLBACK_DB)), "downgrade left columns"
    assert "STARTUP: PASS" in _script(ROLLBACK_DB, STARTUP, flask_env="production")
    for enforce in ("0", "1"):
        out = _script(ROLLBACK_DB, PRE_IDENTITY_CHECK, OLD_IDENTITIES=identities, ENFORCE=enforce)
        assert "PRE_IDENTITY_OK" in out
    rotated = "PG18-MFA-ROTATED-AFTER-DOWNGRADE-" + secrets.token_hex(8)
    assert "ROTATED_KEY_OK" in _script(ROLLBACK_DB, ROTATED_KEY_CHECK,
                                       OLD_IDENTITIES=identities, SECRET_KEY=rotated)

    _migrate(ROLLBACK_DB, "upgrade", HEAD)
    assert _version(ROLLBACK_DB) == HEAD
    assert IDENTITY_USER_COLUMNS <= _user_columns(ROLLBACK_DB)
    # Table-level grants of the restricted login cover the re-added columns.
    assert "STARTUP: PASS" in _script(ROLLBACK_DB, STARTUP, flask_env="production")
    assert "POST_UPGRADE_OK" in _script(ROLLBACK_DB, POST_UPGRADE_CHECK)
    print(f"ROLLBACK_OK: {HEAD} -> {PRE_IDENTITY_HEAD} -> {HEAD}")


def main() -> int:
    _guard()
    _pin_cluster()
    failure = None
    try:
        _create_runtime_role()
        concurrency()
        rollback()
    except BaseException as exc:  # noqa: BLE001 - cleanup must still run
        failure = exc
    finally:
        try:
            leftovers = _cleanup()
        except Abort as exc:
            leftovers = [str(exc)]
    if leftovers:
        print("CLEANUP_INCOMPLETE: " + "; ".join(leftovers))
    if failure is not None:
        raise failure
    if leftovers or _created_dbs or _created_roles:
        return 1
    print(f"CLEANUP_OK: dropped only run {RUN_ID} objects")
    print("IDENTITY_MFA_PG18_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
