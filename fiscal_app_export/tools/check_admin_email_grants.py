"""Read-only report: who would lose privileges when ADMIN_EMAILS stops granting them.

Run it BEFORE deploying the change that removes the ADMIN_EMAILS grant, with the
same DATABASE_URL, ADMIN_EMAILS and FISCAL_ADVISOR_EMAILS as the web service:

    python tools/check_admin_email_grants.py

It only reads `users` (id, role, is_active, email), inside a READ ONLY
transaction on PostgreSQL, and never prints a full address or the database URL.
It does not import the Flask app, so it also runs against older releases.

Exit status: 0 nobody is affected, 1 review required, 2 could not determine.
"""
import os
import sys

from sqlalchemy import create_engine, text


def _emails(env, name):
    return frozenset(
        value.strip().lower() for value in env.get(name, "").split(",") if value.strip()
    )


def _mask(email):
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain[:1]}***"


def _url(env):
    url = env.get("DATABASE_URL", "")
    if not url:
        raise ValueError("DATABASE_URL missing")
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


def build_report(env):
    admin_emails = _emails(env, "ADMIN_EMAILS")
    advisor_emails = _emails(env, "FISCAL_ADVISOR_EMAILS")
    engine = create_engine(_url(env))
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                if engine.dialect.name == "postgresql":
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                rows = conn.execute(
                    text("SELECT id, role, is_active, email FROM users ORDER BY id")
                ).all()
            finally:
                transaction.rollback()
    finally:
        engine.dispose()

    affected, seen, role_admins = [], set(), []
    for user_id, role, is_active, email in rows:
        normalized = (email or "").strip().lower()
        if role == "admin" and is_active:
            role_admins.append(user_id)
        if normalized not in admin_emails:
            continue
        seen.add(normalized)
        if role == "admin":
            continue
        keeps_advisor = role == "fiscal_advisor" or normalized in advisor_emails
        affected.append({
            "user_id": user_id,
            "role": role,
            "active": bool(is_active),
            "email": _mask(normalized),
            "loses": "admin" if keeps_advisor else "admin+fiscal_advisor",
        })
    return {
        "configured": len(admin_emails),
        "active_role_admins": role_admins,
        "affected": affected,
        "without_account": sorted(_mask(e) for e in admin_emails - seen),
    }


def main(env=None):
    try:
        report = build_report(os.environ if env is None else env)
    except Exception as exc:
        # Driver messages can contain the DSN; print only the exception type.
        print(f"INDETERMINATE ({type(exc).__name__})", file=sys.stderr)
        return 2

    print(f"Entradas en ADMIN_EMAILS: {report['configured']}")
    ids = ", ".join(map(str, report["active_role_admins"])) or "NINGUNA"
    print(f"Cuentas activas con role='admin' (conservan el acceso): {ids}")
    print(f"Cuentas que perderían privilegios: {len(report['affected'])}")
    for item in report["affected"]:
        state = "activa" if item["active"] else "inactiva"
        print(f"  id={item['user_id']} role={item['role']} {state} "
              f"{item['email']} pierde={item['loses']}")
    for masked in report["without_account"]:
        print(f"  sin cuenta asociada: {masked}")
    if not report["active_role_admins"]:
        print("ATENCIÓN: no hay ninguna cuenta activa con role='admin'. "
              "Desplegar la retirada dejaría la aplicación sin administradores.")
    review = report["affected"] or not report["active_role_admins"]
    print("RESULTADO: REVISAR" if review else "RESULTADO: SIN CUENTAS AFECTADAS")
    return 1 if review else 0


if __name__ == "__main__":
    raise SystemExit(main())
