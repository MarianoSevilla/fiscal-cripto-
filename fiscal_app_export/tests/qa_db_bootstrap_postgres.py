"""Real PostgreSQL isolation tests for bootstrap_db.py.

Runs ONLY in the GitHub Actions job with an ephemeral postgres:18 container.
Uses synthetic data and transient test databases; never connects to Railway.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql

DIR = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PORT = 5432
USER = "postgres"
PASSWORD = "ci-only-test-password"
HEAD = "d6e7f8a9b0c1"  # identity, MFA and owner suspension columns
PRE_IDENTITY_HEAD = "c5d6e7f8a9b0"
PRE_RECOVERY_HEAD = "a2b3c4d5e6f7"
PRE_CREDITS_HEAD = "z9a0b1c2d3e4"
CREDIT_TABLES = (
    "credit_wallets", "credit_ledger_entries", "credit_purchases",
    "credit_stripe_event_receipts", "credit_analyses",
    "credit_report_artifacts",
)


def _create_db(name: str) -> str:
    conn = psycopg2.connect(
        host=HOST, port=PORT, user=USER, password=PASSWORD, dbname="postgres"
    )
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('server_version_num')::integer")
            version_num = cur.fetchone()[0]
            if not 180000 <= version_num < 190000:
                raise AssertionError(
                    f"PG18 transition test requires PostgreSQL 18; got {version_num}"
                )
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    finally:
        conn.close()
    return name


def _db_conn(name: str):
    return psycopg2.connect(
        host=HOST, port=PORT, user=USER, password=PASSWORD, dbname=name
    )


def _env(name: str) -> dict[str, str]:
    result = os.environ.copy()
    result.update({
        "FLASK_ENV": "production",
        "SECRET_KEY": "CI-TEST-ONLY-DO-NOT-USE-IN-PRODUCTION-123",
        "DATABASE_URL": (
            f"postgresql://{USER}:{PASSWORD}@{HOST}:{PORT}/{name}"
        ),
        "RESEND_API_KEY": "",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
    })
    return result


def _run(name: str, script: str, *, success: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=DIR, env=_env(name), text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=150, check=False,
    )
    if success != (proc.returncode == 0):
        raise AssertionError(
            f"Database={name}, rc={proc.returncode}, expected_success={success}\n"
            + proc.stdout[-6500:]
        )
    return proc


def _bootstrap(name: str, success: bool = True) -> subprocess.CompletedProcess:
    return _run(
        name,
        "from bootstrap_db import main; main()",
        success=success,
    )


def _startup(name: str, success: bool = True) -> subprocess.CompletedProcess:
    return _run(
        name,
        "from startup_schema_gate import main; main()",
        success=success,
    )


def _healthz(name: str) -> None:
    _run(name, """
from app import app
response = app.test_client().get('/healthz', base_url='https://marianosevilla.com')
assert response.status_code == 200, response.status_code
""")


def _table_count(name: str) -> int:
    with _db_conn(name) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema='public' AND table_type='BASE TABLE'"
        )
        return cur.fetchone()[0]


def _assert_version(name: str, expected: str = HEAD) -> None:
    with _db_conn(name) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        assert cur.fetchall() == [(expected,)], "Alembic head mismatch"


def _build_pre_credit_schema(name: str) -> None:
    """Create the real pre-MVP revision on ephemeral PG18, without credit DDL."""
    script = f"""
from app import app, db
from bootstrap_db import FRESH_SCHEMA_BASELINE
from flask_migrate import stamp, upgrade
from startup_schema_gate import CREDIT_SCHEMA_TABLES, PRE_CREDITS_HEAD
with app.app_context():
    for table_name in CREDIT_SCHEMA_TABLES:
        db.metadata.remove(db.metadata.tables[table_name])
    db.create_all()
    stamp(revision=FRESH_SCHEMA_BASELINE)
    upgrade(revision=PRE_CREDITS_HEAD)
    # create_all used the current models: remove the later identity columns,
    # otherwise the transitional cold starts below would prove nothing.
    from sqlalchemy import text
    from startup_schema_gate import IDENTITY_COLUMNS
    with db.engine.begin() as conn:
        for table, columns in IDENTITY_COLUMNS.items():
            for column in sorted(columns):
                conn.execute(text("ALTER TABLE " + table + " DROP COLUMN " + column))
"""
    _run(name, script)


def _upgrade_to_credit_head(name: str) -> None:
    _run(name, f"""
from app import app
from flask_migrate import upgrade
with app.app_context():
    upgrade(revision={HEAD!r})
""")


def _upgrade_to_pre_recovery_head(name: str) -> None:
    _run(name, f"""
from app import app
from flask_migrate import upgrade
with app.app_context():
    upgrade(revision={PRE_RECOVERY_HEAD!r})
""")


def main() -> None:
    # 1. Fresh PostgreSQL: importing Flask or entering Gunicorn MUST NOT
    # auto-create tables, indexes, constraints, or any other database objects.
    fresh = _create_db("bootstrap_fresh_ci")
    assert _table_count(fresh) == 0
    _run(fresh, "import app; assert app.app")
    assert _table_count(fresh) == 0, "Flask import unexpectedly created tables"
    _startup(fresh, success=False)
    assert _table_count(fresh) == 0, "Startup schema gate unexpectedly executed DDL"
    # Explicit bootstrap remains available only as a separately authorized
    # maintenance command; it is absent from the Procfile.
    _bootstrap(fresh)
    _assert_version(fresh)
    _startup(fresh)
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT headline FROM resources WHERE slug = 'experimento-bitcoin'"
        )
        row = cur.fetchone()
        assert row and row[0], "Legacy seed/data migrations were skipped"

    # 1b. The transitional build must cold-start against the real prior
    # production head, then remain startable after the additive migration.
    transition = _create_db("bootstrap_credit_transition_ci")
    _build_pre_credit_schema(transition)
    _assert_version(transition, PRE_CREDITS_HEAD)
    with _db_conn(transition) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname='public'"
        )
        assert not (set(CREDIT_TABLES) & {row[0] for row in cur.fetchall()}), (
            "pre-credit fixture unexpectedly contains credit tables"
        )
    _startup(transition)  # fresh process == service restart on old schema
    _startup(transition)
    _healthz(transition)
    with _db_conn(transition) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE credit_wallets (user_id INTEGER PRIMARY KEY)")
    partial_count = _table_count(transition)
    _startup(transition, success=False)
    assert _table_count(transition) == partial_count, (
        "startup gate changed a partial pre-credit schema"
    )
    with _db_conn(transition) as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE credit_wallets")
    _startup(transition)  # recovery to known old schema; no automatic repair
    _upgrade_to_pre_recovery_head(transition)
    _assert_version(transition, PRE_RECOVERY_HEAD)
    _startup(transition)  # app can roll out before the additive recovery migration
    _healthz(transition)
    _run(transition, f"""
from app import app, db
from flask_migrate import upgrade
with app.app_context():
    upgrade(revision={PRE_IDENTITY_HEAD!r})
""")
    _assert_version(transition, PRE_IDENTITY_HEAD)
    _startup(transition)  # app can roll out before the additive identity migration
    _healthz(transition)
    _run(transition, """
from app import app, db
from models import User, identity_schema_ready
with app.app_context():
    assert not identity_schema_ready()
    user = User(email="pre-identity@example.invalid", full_name="Fictitious User")
    db.session.add(user)
    db.session.commit()
    loaded = User.query.filter_by(email="pre-identity@example.invalid").one()
    assert loaded.get_id().startswith(f"v1:{loaded.id}:")
    db.session.delete(loaded)
    db.session.commit()
""")
    _upgrade_to_credit_head(transition)
    _assert_version(transition)
    _startup(transition)  # fresh process == service restart on migrated schema
    _startup(transition)
    _healthz(transition)

    # A version marker alone is insufficient: incomplete migration artifacts
    # fail closed, and the read-only gate does not repair them.
    with _db_conn(transition) as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE credit_ledger_entries")
    count_before = _table_count(transition)
    _startup(transition, success=False)
    assert _table_count(transition) == count_before

    # 2. Existing, fully versioned database with user data must retain that data.
    _run(fresh, """
from app import app, db
from models import User
with app.app_context():
    db.session.add(User(email="fixture@example.invalid", full_name="Fictitious User"))
    db.session.commit()
""")
    _bootstrap(fresh)
    _assert_version(fresh)
    _startup(fresh)
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute("SELECT full_name FROM users WHERE email = %s",
                    ("fixture@example.invalid",))
        assert cur.fetchone() == ("Fictitious User",)
        cur.execute("SELECT COUNT(*) FROM resources WHERE slug = 'experimento-bitcoin'")
        assert cur.fetchone()[0] == 1, "Seed duplicated on second boot"

    # 3. Populated but UNVERSIONED database must fail closed; do not stamp it.
    legacy = _create_db("bootstrap_unversioned_ci")
    _run(legacy, """
from app import app, db
from models import User
with app.app_context():
    # This fixture deliberately creates an unversioned schema, rather than
    # depending on the now forbidden side effect of importing app.py.
    db.create_all()
    db.session.add(User(email="existing@example.invalid"))
    db.session.commit()
""")
    failed = _bootstrap(legacy, success=False)
    assert "already contains records" in failed.stdout
    with _db_conn(legacy) as conn, conn.cursor() as cur:
        cur.execute("SELECT email FROM users WHERE email = %s",
                    ("existing@example.invalid",))
        assert cur.fetchone() == ("existing@example.invalid",)
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_name = 'alembic_version' AND table_schema='public'"
        )
        # No stamping performed: app import and the failed bootstrap
        # must leave this populated unversioned schema untouched.
        if cur.fetchone()[0]:
            cur.execute("SELECT COUNT(*) FROM alembic_version")
            assert cur.fetchone()[0] == 0

    # 4. Incomplete, UNVERSIONED legacy table must fail closed, even if empty.
    incomplete = _create_db("bootstrap_incomplete_ci")
    with _db_conn(incomplete) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE users (id SERIAL PRIMARY KEY, email VARCHAR(254))")
    before = _table_count(incomplete)
    _run(incomplete, "import app; assert app.app")
    assert _table_count(incomplete) == before, "Import repaired a partial schema"
    _startup(incomplete, success=False)
    assert _table_count(incomplete) == before, "Read-only startup repaired partial schema"
    failed = _bootstrap(incomplete, success=False)
    assert "schema differs" in failed.stdout or "complete application schema" in failed.stdout
    assert _table_count(incomplete) == before, "Bootstrap repaired partial schema"

    # 5. Wrong Alembic head is a hard startup NO-GO, not an automatic upgrade.
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute("UPDATE alembic_version SET version_num='v5w6x7y8z9a0'")
    before = _table_count(fresh)
    _startup(fresh, success=False)
    assert _table_count(fresh) == before
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        assert cur.fetchall() == [("v5w6x7y8z9a0",)]
        cur.execute("UPDATE alembic_version SET version_num=%s", (HEAD,))
    _startup(fresh)

    # 6. Missing S01 integrity constraint also fails shut even at correct head.
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE s01_stripe_checkout_attempts DROP CONSTRAINT ck_s01_attempt_currency")
    _startup(fresh, success=False)
    with _db_conn(fresh) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM pg_constraint "
            "WHERE conrelid='s01_stripe_checkout_attempts'::regclass "
            "AND conname='ck_s01_attempt_currency'"
        )
        assert cur.fetchone()[0] == 0, "Read-only gate recreated a missing constraint"

    print(
        "S01 G04: import without DDL PASS; fresh explicit bootstrap PASS; "
        "repeated existing versioned PASS; populated unversioned FAIL-CLOSED PASS; "
        "partial schema FAIL-CLOSED PASS; stale head FAIL-CLOSED PASS; "
        "missing constraint FAIL-CLOSED PASS; startup READ ONLY PASS"
    )


if __name__ == "__main__":
    main()
