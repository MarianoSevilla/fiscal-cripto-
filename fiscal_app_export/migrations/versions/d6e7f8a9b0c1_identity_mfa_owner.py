"""Session revocation, MFA and owner suspension columns.

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0

Additive only, on existing tables: no new relations, so the existing
table-level grants of the restricted runtime login already cover them.
`fifo_reports.credit_exempt` stays unused until the credits PR.
"""
from alembic import op


revision = "d6e7f8a9b0c1"
down_revision = "c5d6e7f8a9b0"
branch_labels = None
depends_on = None


_USER_COLUMNS = (
    ("session_version", "INTEGER NOT NULL DEFAULT 0"),
    ("mfa_secret_encrypted", "TEXT NULL"),
    ("mfa_pending_secret_encrypted", "TEXT NULL"),
    ("mfa_enabled_at", "TIMESTAMP NULL"),
    ("mfa_last_used_step", "BIGINT NULL"),
    ("mfa_recovery_hashes", "TEXT NULL"),
    ("mfa_grant_hash", "VARCHAR(64) NULL"),
    ("mfa_grant_expires_at", "TIMESTAMP NULL"),
    ("mfa_failed_count", "INTEGER NOT NULL DEFAULT 0"),
    ("mfa_locked_until", "TIMESTAMP NULL"),
    ("owner_suspended_at", "TIMESTAMP NULL"),
)


def upgrade():
    # Fail fast instead of queueing behind a long transaction and blocking logins.
    op.execute("SET LOCAL lock_timeout = '5s'")
    # IF NOT EXISTS: the explicit fresh bootstrap creates current ORM tables first.
    for name, definition in _USER_COLUMNS:
        op.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {name} {definition}")
    op.execute(
        "ALTER TABLE fifo_reports "
        "ADD COLUMN IF NOT EXISTS credit_exempt BOOLEAN NOT NULL DEFAULT false"
    )


def downgrade():
    # Destroys MFA enrolments, owner suspensions and session revocations.
    # See the rollback notes of the PR before running it.
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE fifo_reports DROP COLUMN IF EXISTS credit_exempt")
    for name, _definition in reversed(_USER_COLUMNS):
        op.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {name}")
