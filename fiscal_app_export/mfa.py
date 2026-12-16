"""TOTP second factor for administrator accounts, and session revocation.

TOTP comes from pyotp, secret encryption from cryptography's Fernet and
recovery-code hashing from bcrypt. This module only composes them.

Threat model for enrolment: a stolen password or a stolen session cookie must
not be enough to install, replace or remove a second factor.
  * first enrolment  : operator-issued one-time code (CLI) + reauthentication
  * replacement      : the above + a current code from the existing device
  * recovery code    : opens a session, never changes the factor
  * removal          : operator CLI only; there is no web route
"""
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timedelta

import bcrypt as _bcrypt
import click
import pyotp
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, jsonify, redirect, request, session
from flask_login import current_user
from sqlalchemy import or_, select, update
from urllib.parse import urlencode

from models import User, db, identity_schema_ready
from security_events import log_event

MAX_FAILURES = 5
LOCK_TIME = timedelta(minutes=15)
GRANT_TTL = timedelta(minutes=15)
FRESH_LOGIN_SECONDS = 600
RECOVERY_CODE_COUNT = 10
ISSUER = "marianosevilla.com"
_SESSION_MARK = "mfa_ok"

# The only endpoints an administrator session can reach before its second factor.
ENDPOINTS_BEFORE_MFA = frozenset({
    "static", "logout", "login", "login_page", "auth_google", "auth_google_callback",
    "mfa.page", "mfa.status", "mfa.verify", "mfa.enroll_start", "mfa.enroll_confirm",
})


class MfaUnavailable(RuntimeError):
    """The encryption key is absent or unusable. Always treated as 'deny'."""


def _now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def _key() -> bytes:
    raw = (current_app.config.get("MFA_ENCRYPTION_KEY") or "").strip()
    if not raw or hmac.compare_digest(
            raw.encode(), str(current_app.config.get("SECRET_KEY") or "").encode()):
        raise MfaUnavailable
    try:
        Fernet(raw.encode())
    except (ValueError, TypeError):
        raise MfaUnavailable from None
    return raw.encode()


def _encrypt_secret(user_id: int, secret: str) -> str:
    # The user id is inside the authenticated plaintext: a ciphertext copied
    # to another row does not decrypt into a valid factor for that account.
    return Fernet(_key()).encrypt(f"{user_id}:{secret}".encode()).decode()


def _decrypt_secret(user_id: int, stored) -> str | None:
    if not stored:
        return None
    try:
        owner, _, secret = Fernet(_key()).decrypt(stored.encode()).decode().partition(":")
    except InvalidToken:
        return None
    return secret if owner == str(user_id) and secret else None


def _state(user_id: int):
    """Fresh row from the database, never the request's cached instance."""
    return db.session.execute(
        select(
            User.role, User.is_active, User.email_verified_at, User.mfa_secret_encrypted,
            User.mfa_pending_secret_encrypted, User.mfa_enabled_at, User.mfa_recovery_hashes,
            User.mfa_grant_hash, User.mfa_grant_expires_at, User.owner_suspended_at,
        ).where(User.id == user_id)
    ).one_or_none()


def _update(user_id: int, *conditions, **values) -> int:
    result = db.session.execute(
        update(User).where(User.id == user_id, *conditions).values(**values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount


# ── session revocation ────────────────────────────────────────────────────────

def revoke_sessions(user_id: int, outcome: str) -> bool:
    """Invalidate every cookie issued so far to this account. Commits."""
    if not identity_schema_ready():
        return False
    changed = _update(user_id, session_version=User.session_version + 1)
    db.session.commit()
    if changed:
        log_event("sessions_revoked", outcome, user_id)
    return bool(changed)


# ── "this session has passed MFA" marker ──────────────────────────────────────

def _mark_value(user, enabled_at: datetime) -> str:
    # Keyed from MFA_ENCRYPTION_KEY, not SECRET_KEY: a leaked session key alone
    # cannot mint a verified session. Bound to the credential-bound identity
    # (which includes session_version), the enrolment and this login.
    key = hmac.new(_key(), b"mfa-session-marker-v1", hashlib.sha256).digest()
    message = f"{user.get_id()}\0{enabled_at.isoformat()}\0{session.get('auth_started_at')}"
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def mark_session(user) -> None:
    state = _state(user.id)
    session[_SESSION_MARK] = _mark_value(user, state.mfa_enabled_at)


def session_is_verified(user) -> bool:
    if not identity_schema_ready():
        return False
    mark = session.get(_SESSION_MARK)
    if not isinstance(mark, str) or len(mark) != 64:
        return False
    state = _state(user.id)
    if state is None or state.mfa_enabled_at is None or not state.mfa_secret_encrypted:
        return False
    try:
        return hmac.compare_digest(mark.encode(), _mark_value(user, state.mfa_enabled_at).encode())
    except MfaUnavailable:
        return False


def access_blocked(user) -> bool:
    """True if this user is an administrator who still owes a second factor."""
    if getattr(user, "role", None) != "admin":
        return False
    enforced = bool(current_app.config.get("MFA_ENFORCEMENT"))
    if not identity_schema_ready():
        return enforced
    state = _state(user.id)
    if state is None:
        return True
    if state.mfa_enabled_at is None:
        return enforced
    return not session_is_verified(user)


def gate_request():
    """before_request: must be registered ahead of any hook with side effects."""
    if request.endpoint in ENDPOINTS_BEFORE_MFA:
        return None
    if "_user_id" not in session or not current_user.is_authenticated:
        return None
    if not access_blocked(current_user):
        return None
    if request.endpoint == "me":
        return jsonify({"user": None, "mfa_required": True})
    log_event("privileged_access_denied", "mfa_required", current_user.id)
    if request.method in ("GET", "HEAD") and not request.path.startswith("/api/"):
        target = request.full_path.rstrip("?")
        return redirect("/mfa?" + urlencode({"next": target}))
    response = jsonify({"error": "Se requiere la verificación en dos pasos.",
                        "code": "mfa_required", "redirect_to": "/mfa"})
    response.status_code = 403
    return response


# ── attempt limiter, persisted so it survives restarts ────────────────────────

def reserve_attempt(user_id: int) -> bool:
    """Count an attempt before checking it. False while the account is locked."""
    now = _now()
    _update(user_id, User.mfa_locked_until.is_not(None), User.mfa_locked_until <= now,
            mfa_failed_count=0, mfa_locked_until=None)
    reserved = _update(user_id, User.mfa_locked_until.is_(None),
                       User.mfa_failed_count < MAX_FAILURES,
                       mfa_failed_count=User.mfa_failed_count + 1)
    newly_locked = 0
    if not reserved:
        newly_locked = _update(user_id, User.mfa_locked_until.is_(None),
                               mfa_locked_until=now + LOCK_TIME)
    db.session.commit()
    if newly_locked:
        log_event("mfa_locked", "locked", user_id)
    return bool(reserved)


def clear_attempts(user_id: int) -> None:
    _update(user_id, mfa_failed_count=0, mfa_locked_until=None)
    db.session.commit()


# ── codes ─────────────────────────────────────────────────────────────────────

def _matching_step(secret: str, code, now: float | None = None) -> int | None:
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    current = int((time.time() if now is None else now) // totp.interval)
    found = None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp.at(step * totp.interval), code):
            found = step
    return found


def consume_totp(user_id: int, code) -> bool:
    """Accept a code from the active device once; its time step is then spent."""
    state = _state(user_id)
    secret = _decrypt_secret(user_id, state.mfa_secret_encrypted) if state else None
    step = _matching_step(secret, code) if secret else None
    if step is None:
        return False
    accepted = _update(
        user_id,
        User.mfa_secret_encrypted == state.mfa_secret_encrypted,
        or_(User.mfa_last_used_step.is_(None), User.mfa_last_used_step < step),
        mfa_last_used_step=step,
    )
    db.session.commit()
    return bool(accepted)


def _normalise_recovery(code) -> str:
    if not isinstance(code, str) or len(code) > 64:
        return ""
    return code.replace("-", "").replace(" ", "").upper()


def _new_recovery_codes():
    plain, hashed = [], []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = base64.b32encode(secrets.token_bytes(10)).decode()
        plain.append("-".join(raw[i:i + 4] for i in range(0, 16, 4)))
        hashed.append(_bcrypt.hashpw(raw.encode(), _bcrypt.gensalt(rounds=10)).decode())
    return plain, json.dumps(hashed)


def consume_recovery_code(user_id: int, code) -> bool:
    candidate = _normalise_recovery(code)
    if len(candidate) != 16 or not candidate.isascii():
        return False
    state = _state(user_id)
    if state is None or not state.mfa_recovery_hashes or state.mfa_enabled_at is None:
        return False
    hashes = json.loads(state.mfa_recovery_hashes)
    for index, stored in enumerate(hashes):
        if _bcrypt.checkpw(candidate.encode(), stored.encode()):
            remaining = json.dumps(hashes[:index] + hashes[index + 1:])
            # Compare-and-swap: two concurrent uses of one code cannot both win.
            spent = _update(user_id, User.mfa_recovery_hashes == state.mfa_recovery_hashes,
                            mfa_recovery_hashes=remaining)
            db.session.commit()
            return bool(spent)
    return False


def _grant_digest(grant) -> str | None:
    if not isinstance(grant, str) or not 20 <= len(grant) <= 128 or not grant.isascii():
        return None
    return hashlib.sha256(grant.encode()).hexdigest()


def grant_is_valid(state, grant) -> bool:
    digest = _grant_digest(grant)
    if not digest or not state.mfa_grant_hash or not state.mfa_grant_expires_at:
        return False
    if state.mfa_grant_expires_at < _now():
        return False
    return hmac.compare_digest(digest, state.mfa_grant_hash)


def issue_grant(user_id: int) -> str:
    grant = secrets.token_urlsafe(24)
    changed = _update(user_id, User.role == "admin", User.is_active.is_(True),
                      mfa_grant_hash=_grant_digest(grant),
                      mfa_grant_expires_at=_now() + GRANT_TTL,
                      mfa_pending_secret_encrypted=None,
                      mfa_failed_count=0, mfa_locked_until=None)
    db.session.commit()
    if not changed:
        raise ValueError("The account does not exist, is inactive or is not an administrator.")
    log_event("mfa_grant_issued", "operator", user_id)
    return grant


def begin_enrolment(user_id: int, email: str) -> tuple[str, str]:
    secret = pyotp.random_base32()
    _update(user_id, mfa_pending_secret_encrypted=_encrypt_secret(user_id, secret))
    db.session.commit()
    log_event("mfa_enrolment_started", "ok", user_id)
    return secret, pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def finish_enrolment(user_id: int, grant, code) -> list[str] | None:
    """Activate the pending factor and spend the grant, atomically."""
    state = _state(user_id)
    if state is None or not grant_is_valid(state, grant):
        return None
    secret = _decrypt_secret(user_id, state.mfa_pending_secret_encrypted)
    step = _matching_step(secret, code) if secret else None
    if step is None:
        return None
    plain, hashed = _new_recovery_codes()
    replacing = state.mfa_enabled_at is not None
    changed = _update(
        user_id,
        User.mfa_grant_hash == state.mfa_grant_hash,
        User.mfa_pending_secret_encrypted == state.mfa_pending_secret_encrypted,
        User.role == "admin", User.is_active.is_(True),
        mfa_secret_encrypted=state.mfa_pending_secret_encrypted,
        mfa_pending_secret_encrypted=None,
        mfa_enabled_at=_now(), mfa_last_used_step=step, mfa_recovery_hashes=hashed,
        mfa_grant_hash=None, mfa_grant_expires_at=None,
        mfa_failed_count=0, mfa_locked_until=None,
        session_version=User.session_version + 1,
    )
    db.session.commit()
    if not changed:
        return None
    log_event("mfa_replaced" if replacing else "mfa_enrolled", "ok", user_id)
    return plain


def reset_factor(user_id: int) -> bool:
    changed = _update(
        user_id, mfa_secret_encrypted=None, mfa_pending_secret_encrypted=None,
        mfa_enabled_at=None, mfa_last_used_step=None, mfa_recovery_hashes=None,
        mfa_grant_hash=None, mfa_grant_expires_at=None,
        mfa_failed_count=0, mfa_locked_until=None,
        session_version=User.session_version + 1,
    )
    db.session.commit()
    if changed:
        log_event("mfa_reset", "operator", user_id)
    return bool(changed)


def set_owner_suspension(user_id: int, suspended: bool) -> bool:
    values = {"owner_suspended_at": _now() if suspended else None}
    if suspended:
        values["session_version"] = User.session_version + 1
    changed = _update(user_id, **values)
    db.session.commit()
    if changed:
        log_event("owner_suspended" if suspended else "owner_reactivated", "operator", user_id)
    return bool(changed)


# ── operator commands ─────────────────────────────────────────────────────────

def register_cli(app):
    def command(name, help_text):
        def decorator(action):
            @click.option("--user-id", required=True, type=click.IntRange(min=1))
            def run(user_id):
                if not identity_schema_ready():
                    raise click.ClickException("Apply migration d6e7f8a9b0c1 first.")
                action(user_id)
            return app.cli.command(name, help=help_text)(run)
        return decorator

    def require(ok):
        if not ok:
            raise click.ClickException("User not found.")

    @command("mfa-issue-code", "Issue a one-time code (15 min) to enrol or replace an admin's MFA.")
    def _issue(user_id):
        try:
            _key()
        except MfaUnavailable:
            raise click.ClickException(
                "MFA_ENCRYPTION_KEY is missing, invalid or equal to SECRET_KEY.") from None
        try:
            grant = issue_grant(user_id)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from None
        click.echo("One-time code, valid 15 minutes. It is not stored and will not be shown again:")
        click.echo(grant)

    @command("mfa-reset", "Remove an account's MFA factor and recovery codes; revokes its sessions.")
    def _reset(user_id):
        require(reset_factor(user_id))
        click.echo("MFA removed and sessions revoked.")

    @command("revoke-sessions", "Invalidate every open session of an account.")
    def _revoke(user_id):
        require(revoke_sessions(user_id, "operator"))
        click.echo("Sessions revoked.")

    @command("owner-suspend", "Suspend the owner privilege now; also revokes the account's sessions.")
    def _suspend(user_id):
        require(set_owner_suspension(user_id, True))
        click.echo("Owner privilege suspended and sessions revoked.")

    @command("owner-reactivate", "Lift an owner privilege suspension.")
    def _reactivate(user_id):
        require(set_owner_suspension(user_id, False))
        click.echo("Owner privilege suspension lifted.")
