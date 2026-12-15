"""Read-only, owner-scoped projection of the append-only credit ledger.

The wallet and all displayed values are read in ONE database statement. This
avoids a mixed snapshot while another request settles or credits a purchase.
The accounting order is the ledger id (wallet writes are serialized).
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import text
from models import db

PAGE_SIZE = 6
SQL = """
WITH events AS (
    SELECT id, entry_type, available_delta, reserved_delta, reference_id, created_at,
           SUM(available_delta) OVER (ORDER BY id ROWS UNBOUNDED PRECEDING) AS available_after
    FROM credit_ledger_entries WHERE user_id = :owner
), classified AS (
    SELECT e.*,
           CASE WHEN e.entry_type = 'purchase' THEN e.available_delta ELSE 0 END AS bought,
           CASE WHEN e.entry_type IN ('settle', 'support_reimburse')
                THEN -(e.available_delta + e.reserved_delta) ELSE 0 END AS used
    FROM events e
), totals AS (
    SELECT COALESCE(SUM(bought), 0) AS bought,
           COALESCE(SUM(used), 0) AS used,
           COALESCE(SUM(available_delta), 0) AS ledger_available,
           COALESCE(SUM(reserved_delta), 0) AS ledger_reserved,
           COUNT(CASE WHEN entry_type = 'purchase' THEN 1 END) AS purchase_count,
           COUNT(CASE WHEN entry_type IN ('settle', 'support_reimburse', 'release', 'support_release') THEN 1 END) AS usage_count
    FROM classified
), purchase_page AS (
    SELECT 'purchase' AS kind, e.id AS entry_id, e.entry_type, COALESCE(p.paid_at, e.created_at) AS occurred,
           e.bought AS amount, e.available_after, p.amount_cents, p.status AS purchase_status,
           CAST(NULL AS VARCHAR) AS exchange, CAST(NULL AS VARCHAR) AS result_type
    FROM classified e
    LEFT JOIN credit_purchases p ON p.id = e.reference_id AND p.user_id = :owner
    WHERE e.entry_type = 'purchase'
    ORDER BY e.id DESC LIMIT :limit OFFSET :purchase_offset
), usage_page AS (
    SELECT 'usage' AS kind, e.id AS entry_id, e.entry_type, e.created_at AS occurred,
           e.used AS amount, e.available_after, CAST(NULL AS INTEGER) AS amount_cents, CAST(NULL AS VARCHAR) AS purchase_status,
           a.exchange, a.result_type
    FROM classified e
    LEFT JOIN credit_analyses a ON a.id = e.reference_id AND a.user_id = :owner
    WHERE e.entry_type IN ('settle', 'support_reimburse', 'release', 'support_release')
    ORDER BY e.id DESC LIMIT :limit OFFSET :usage_offset
), exchange_totals AS (
    SELECT 'exchange' AS kind, CAST(NULL AS INTEGER) AS entry_id, CAST(NULL AS VARCHAR) AS entry_type,
           CAST(NULL AS TIMESTAMP) AS occurred, SUM(e.used) AS amount,
           CAST(NULL AS BIGINT) AS available_after, CAST(NULL AS INTEGER) AS amount_cents, CAST(NULL AS VARCHAR) AS purchase_status,
           a.exchange, CAST(NULL AS VARCHAR) AS result_type
    FROM classified e
    LEFT JOIN credit_analyses a ON a.id = e.reference_id AND a.user_id = :owner
    WHERE e.entry_type IN ('settle', 'support_reimburse')
    GROUP BY a.exchange
), detail AS (
    SELECT * FROM purchase_page UNION ALL SELECT * FROM usage_page UNION ALL SELECT * FROM exchange_totals
)
SELECT totals.*, COALESCE(w.available_credits, 0) AS available,
       COALESCE(w.reserved_credits, 0) AS reserved, COALESCE(w.frozen, FALSE) AS frozen,
       detail.*
FROM totals LEFT JOIN credit_wallets w ON w.user_id = :owner
LEFT JOIN detail ON TRUE
ORDER BY detail.kind, detail.entry_id DESC
"""

EXCHANGE_NAMES = {
    "binance": "Binance", "bit2me": "Bit2Me", "bitget": "Bitget",
    "bitvavo": "Bitvavo", "coinbase": "Coinbase", "cryptocom": "Crypto.com",
    "kraken": "Kraken", "kucoin": "KuCoin", "mexc": "MEXC",
    "nexo": "Nexo", "uphold": "Uphold",
}


def _date(value, *, with_time=False):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo("Europe/Madrid")).strftime(
        "%d/%m/%Y · %H:%M" if with_time else "%d/%m/%Y")


def format_euros(cents):
    if cents is None:
        return "—"
    return f"{cents // 100},{cents % 100:02d} €"


def _report(row):
    if row["entry_type"] == "support_reimburse":
        return "Devolución de créditos"
    if row["entry_type"] in ("release", "support_release"):
        return "Reserva liberada"
    return {"definitive": "FIFO definitivo", "provisional": "FIFO provisional"}.get(
        row["result_type"], "Análisis FIFO")


def credit_usage(user_id, *, purchase_page=1, usage_page=1):
    rows = db.session.execute(text(SQL), {
        "owner": user_id, "limit": PAGE_SIZE,
        "purchase_offset": (purchase_page - 1) * PAGE_SIZE,
        "usage_offset": (usage_page - 1) * PAGE_SIZE,
    }).mappings().all()
    first = rows[0]
    bought, used, available, reserved = (int(first[k]) for k in (
        "bought", "used", "available", "reserved"))
    # Fail closed on unreconciled ledgers, without writing or inventing amounts.
    if (min(bought, used, available, reserved) < 0
            or available != first["ledger_available"]
            or reserved != first["ledger_reserved"]
            or bought != used + available + reserved):
        raise ValueError("Unreconciled credit wallet")
    result = dict(bought=bought, used=used, available=available, reserved=reserved,
                  frozen=bool(first["frozen"]), purchases=[], usages=[], exchanges=[],
                  purchase_count=int(first["purchase_count"]), usage_count=int(first["usage_count"]))
    total = bought
    parts = [(100 * n / total if total else 0) for n in (used, reserved, available)]
    rounded = [int(n) for n in parts]
    if total:
        for i in sorted(range(3), key=lambda i: parts[i] - rounded[i], reverse=True)[:100 - sum(rounded)]:
            rounded[i] += 1
    result.update(used_width=parts[0], reserved_width=parts[1], available_width=parts[2],
                  used_pct=rounded[0], reserved_pct=rounded[1], available_pct=rounded[2])
    by_exchange = {}
    for row in rows:
        kind = row["kind"]
        if kind == "purchase":
            result["purchases"].append(dict(
                date=_date(row["occurred"]), price=format_euros(row["amount_cents"]),
                amount=int(row["amount"]), available=int(row["available_after"]),
                under_review=row["purchase_status"] in ("refund_review", "refunded"),
            ))
        elif kind == "usage":
            result["usages"].append(dict(
                date=_date(row["occurred"], with_time=True), report=_report(row),
                exchange=EXCHANGE_NAMES.get(row["exchange"], "No disponible"),
                amount=int(row["amount"]), available=int(row["available_after"]),
            ))
        elif kind == "exchange":
            name = EXCHANGE_NAMES.get(row["exchange"], "No disponible")
            by_exchange[name] = by_exchange.get(name, 0) + int(row["amount"])
    if sum(by_exchange.values()) != used or any(n < 0 for n in by_exchange.values()):
        raise ValueError("Unreconciled usage breakdown")
    result["exchanges"] = [
        dict(name=name, amount=n, width=100 * n / used if used else 0)
        for name, n in sorted(by_exchange.items(), key=lambda item: (-item[1], item[0])) if n
    ]
    return result
