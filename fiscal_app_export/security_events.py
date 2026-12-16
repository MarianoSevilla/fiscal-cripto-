"""Security event log with a closed set of fields.

One JSON object per line on stdout. Callers can only supply an event name, an
outcome and a numeric user id; the Flask endpoint name is added here. There is
deliberately no free-form field, so emails, codes, secrets, tokens and URLs
(some contain tokens) cannot reach the log through this module.
"""
import json
import logging
import sys

from flask import has_request_context, request

EVENTS = frozenset({
    "mfa_grant_issued",
    "mfa_enrolment_started",
    "mfa_enrolled",
    "mfa_replaced",
    "mfa_verified",
    "mfa_recovery_used",
    "mfa_failed",
    "mfa_locked",
    "mfa_reset",
    "sessions_revoked",
    "password_changed",
    "password_reset",
    "owner_suspended",
    "owner_reactivated",
    "privileged_access_denied",
})
OUTCOMES = frozenset({
    "ok", "denied", "locked", "mfa_required", "role", "bad_code",
    "bad_grant", "bad_reauth", "logout", "logout_all", "operator",
})

logger = logging.getLogger("security_events")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)


def log_event(event: str, outcome: str, user_id=None) -> None:
    if event not in EVENTS or outcome not in OUTCOMES:
        raise ValueError("unknown security event or outcome")
    record = {"security_event": event, "outcome": outcome}
    if type(user_id) is int:
        record["user_id"] = user_id
    if has_request_context() and request.endpoint:
        record["endpoint"] = request.endpoint
    logger.info(json.dumps(record, sort_keys=True))
