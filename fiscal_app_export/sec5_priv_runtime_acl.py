"""SEC5-PRIV: grant only existing ORM-table DML + owned sequences.

Preparatorio: NO invocado por Flask, Procfile, migraciones ni Railway.
Un operador debe autorizar por separado cualquier creación de roles o cambio
de permisos en una base persistente. La prueba CI usa PostgreSQL desechable.
"""
from __future__ import annotations

from psycopg2 import sql


# Fail closed on schema drift with named tables, not a brittle table count.
# This inventory is intentionally reviewed alongside ORM/migration changes.
EXPECTED_ORM_TABLES = frozenset({
    "advisory_audit_log", "advisory_internal_notes", "communication_campaigns",
    "communication_deliveries", "contactos", "credit_analyses",
    "credit_ledger_entries", "credit_purchases", "credit_report_artifacts",
    "credit_stripe_event_receipts", "credit_support_resolutions", "credit_wallets", "fifo_reports",
    "fiscal_advisory_files", "fiscal_advisory_requests",
    "fiscal_advisory_status_history", "incidents", "processing_errors",
    "resource_requests", "resources", "s01_stripe_checkout_attempts",
    "s01_stripe_event_receipts", "s01_stripe_notification_outbox", "users",
})


def grant_existing_runtime_acl(cursor, *, login: str, model_tables: set[str]) -> dict:
    """Apply explicit grants. Caller owns the transaction and creates LOGIN.

    Never adds privileges for future tables, tables outside the ORM, roles,
    schema CREATE, or TRUNCATE. A database administrator executes this only
    after separately validating the instance, database and target identity.
    """
    if not login or model_tables != EXPECTED_ORM_TABLES:
        missing = EXPECTED_ORM_TABLES - model_tables
        unexpected = model_tables - EXPECTED_ORM_TABLES
        raise ValueError(
            "SEC5 runtime ACL: unexpected ORM inventory; "
            f"missing={sorted(missing)} unexpected={sorted(unexpected)}"
        )
    if any(not name or "." in name or "\x00" in name for name in model_tables):
        raise ValueError("SEC5 runtime ACL: invalid table identifier")

    # Refuse a privileged/multi-role identity before the first GRANT.
    cursor.execute("""
        SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb,
               rolcreaterole, rolreplication, rolinherit
        FROM pg_roles WHERE rolname = %s
    """, (login,))
    if cursor.fetchone() != (True, False, False, False, False, False, False):
        raise ValueError("SEC5 runtime ACL: target role is not a safe LOGIN")
    cursor.execute("""
        SELECT EXISTS(
            SELECT 1 FROM pg_auth_members m
            JOIN pg_roles r ON r.oid = m.member
            WHERE r.rolname = %s
        )
    """, (login,))
    if cursor.fetchone()[0]:
        raise ValueError("SEC5 runtime ACL: target role has memberships")
    cursor.execute(
        "SELECT has_schema_privilege(%s, 'public', 'CREATE'), "
        "has_database_privilege(%s, current_database(), 'CREATE')",
        (login, login),
    )
    if cursor.fetchone() != (False, False):
        raise ValueError("SEC5 runtime ACL: target role has DDL privileges")

    cursor.execute(
        "SELECT current_setting('server_version_num')::integer / 10000"
    )
    if cursor.fetchone()[0] != 18:
        raise ValueError("SEC5 runtime ACL: PostgreSQL 18 required")

    cursor.execute("""
        SELECT c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r','p')
    """)
    actual = {row[0] for row in cursor.fetchall()}
    if "alembic_version" not in actual or not model_tables <= actual:
        raise ValueError("SEC5 runtime ACL: missing tables; no grant")

    cursor.execute("""
        SELECT seq.relname FROM pg_class seq
        JOIN pg_namespace sn ON sn.oid = seq.relnamespace
        JOIN pg_depend d ON d.objid = seq.oid
            AND d.classid = 'pg_class'::regclass
            AND d.refclassid = 'pg_class'::regclass
            AND d.deptype IN ('a','i')
        JOIN pg_class t ON t.oid = d.refobjid
        JOIN pg_namespace tn ON tn.oid = t.relnamespace
        WHERE seq.relkind = 'S' AND sn.nspname = 'public'
            AND tn.nspname = 'public' AND t.relname = ANY(%s)
    """, (sorted(model_tables),))
    owned_sequences = {row[0] for row in cursor.fetchall()}

    # Security boundary: no ALL TABLES IN SCHEMA and no default privileges.
    # The future blocking vault must be in a separate restricted schema.
    cursor.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
        sql.Identifier(cursor.connection.info.dbname), sql.Identifier(login)))
    cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
        sql.Identifier(login)))
    for table in sorted(model_tables):
        cursor.execute(sql.SQL(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{} TO {}"
        ).format(sql.Identifier(table), sql.Identifier(login)))
    cursor.execute(sql.SQL(
        "GRANT SELECT ON TABLE public.alembic_version TO {}"
    ).format(sql.Identifier(login)))
    for sequence in sorted(owned_sequences):
        cursor.execute(sql.SQL(
            "GRANT USAGE, SELECT ON SEQUENCE public.{} TO {}"
        ).format(sql.Identifier(sequence), sql.Identifier(login)))
    return {"orm_tables": len(model_tables),
            "sequences": len(owned_sequences),
            "alembic_readonly": True, "future_grants": False}
