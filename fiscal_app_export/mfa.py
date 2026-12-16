"""TOTP second factor for administrator accounts, and session revocation.

TOTP comes from pyotp, secret encryption from cryptography's Fernet and
recovery-code hashing from bcrypt. This module only composes them.

Threat model for enrolment: a stolen password or a stolen session cookie must
not be enough to install, replace or remove a second factor.
  * first enrolment  : operator-issued one-time code (CLI) + reauthentication
  * replacement      : the above + a current code from the existing device
  * recovery code    : opens a session, never changes the factor
  * removal          : operator CLI only; there is no web route

Reauthentication. Password accounts type their password again. Google does
not give a relying party a verifiable proof of a recent sign-in by default
(`auth_time` only exists if enabled in the Google project and requested), and
a recent sign-in in this application proves nothing about one at Google. So a
Google-only account has no self-service reauthentication: the operator code
must be issued for the exact login, after an out-of-band identity check, by
quoting that login's session reference (see docs/security/MFA_OPERATOR_RUNBOOK.md).

Every write that changes MFA state is a single conditional UPDATE that
re-checks, at the moment it applies, the account state, the operator code and
its expiry, and the session version the request authenticated with. A
concurrent revocation, suspension, reset or code reissue makes it match no row.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from datetime import datetime, timedelta

import bcrypt as _bcrypt
import click
import pyotp
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app, jsonify, redirect, request, session
from flask_login import current_user
from sqlalchemy import or_, select, update

from auth_flow import safe_auth_next, session_identity
from models import User, db, identity_schema_ready
from security_events import log_event

MAX_FAILURES = 5
LOCK_TIME = timedelta(minutes=15)
GRANT_TTL = timedelta(minutes=15)
RECOVERY_CODE_COUNT = 10
ISSUER = "marianosevilla.com"
LOGIN_ID_KEY = "auth_login_id"
NEXT_KEY = "mfa_next"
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


def _mac(label: bytes, message: str) -> str:
    key = hmac.new(_key(), label, hashlib.sha256).digest()
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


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


def _encrypt_pending(user_id: int, binding: str, secret: str) -> str:
    return Fernet(_key()).encrypt(f"pending-v1:{user_id}:{binding}:{secret}".encode()).decode()


def _decrypt_pending(user_id: int, binding: str, stored) -> str | None:
    """The pending secret only opens for the grant, login and version it was made for."""
    if not stored:
        return None
    try:
        plain = Fernet(_key()).decrypt(stored.encode()).decode()
    except InvalidToken:
        return None
    tag, owner, bound, secret = (plain.split(":", 3) + ["", "", "", ""])[:4]
    if tag != "pending-v1" or owner != str(user_id) or not secret:
        return None
    return secret if hmac.compare_digest(bound.encode(), binding.encode()) else None


# ── account state: one statement, one snapshot ───────────────────────────────

def _state(user_id: int):
    """Fresh row from the database, never the request's cached instance.

    Everything a decision needs comes from this single SELECT, so identity,
    session version, role, suspension and MFA are judged on one coherent row.
    """
    return db.session.execute(
        select(
            User.role, User.is_active, User.email_verified_at, User.password_hash,
            User.google_id, User.session_version, User.mfa_secret_encrypted,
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


def _identity(user_id: int, state) -> str:
    return session_identity(user_id, state.password_hash, state.google_id,
                            current_app.config["SECRET_KEY"], state.session_version or 0)


def cookie_matches(user_id: int, state) -> bool:
    """This request's cookie is still the account's current identity."""
    if state is None:
        return False
    cookie = session.get("_user_id")
    return isinstance(cookie, str) and hmac.compare_digest(
        cookie.encode(), _identity(user_id, state).encode())


def login_id() -> str | None:
    value = session.get(LOGIN_ID_KEY)
    if isinstance(value, str) and 32 <= len(value) <= 64 and value.isascii():
        return value
    return None


def session_reference(lid: str) -> str:
    """Short, non-secret label of one login, read out to the operator."""
    raw = base64.b32encode(bytes.fromhex(_mac(b"mfa-session-reference-v1", lid))[:5]).decode()
    return f"{raw[:4]}-{raw[4:]}"


def _normalise_reference(value) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.replace("-", "").replace(" ", "").upper()
    if len(cleaned) != 8 or not cleaned.isascii() or not cleaned.isalnum():
        return None
    return f"{cleaned[:4]}-{cleaned[4:]}"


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

def _mark_value(identity: str, enabled_at: datetime, lid: str) -> str:
    # Keyed from MFA_ENCRYPTION_KEY, not SECRET_KEY: a leaked session key alone
    # cannot mint a verified session. Bound to the credential-bound identity
    # (which includes session_version), the enrolment and this login's random id.
    return _mac(b"mfa-session-marker-v2", f"{identity}\0{enabled_at.isoformat()}\0{lid}")


def _verified(user_id: int, state) -> bool:
    mark, lid = session.get(_SESSION_MARK), login_id()
    if state is None or lid is None or not isinstance(mark, str) or len(mark) != 64:
        return False
    if state.mfa_enabled_at is None or not state.mfa_secret_encrypted:
        return False
    if not cookie_matches(user_id, state):
        return False
    try:
        expected = _mark_value(_identity(user_id, state), state.mfa_enabled_at, lid)
    except MfaUnavailable:
        return False
    return hmac.compare_digest(mark.encode(), expected.encode())


def mark_session(user_id: int) -> bool:
    """Mark this login as verified, only if its cookie is still current."""
    state, lid = _state(user_id), login_id()
    if state is None or lid is None or state.mfa_enabled_at is None:
        return False
    if not cookie_matches(user_id, state):
        return False
    session[_SESSION_MARK] = _mark_value(_identity(user_id, state), state.mfa_enabled_at, lid)
    return True


def session_is_verified(user) -> bool:
    if not identity_schema_ready():
        return False
    return _verified(user.id, _state(user.id))


def access_blocked(user) -> bool:
    """True if this user is an administrator who still owes a second factor."""
    if getattr(user, "role", None) != "admin":
        return False
    try:
        enforced = bool(current_app.config.get("MFA_ENFORCEMENT"))
        if not identity_schema_ready():
            return enforced
        state = _state(user.id)
        # The cached role says admin; if the row no longer does, grant nothing.
        if state is None or state.role != "admin" or not state.is_active:
            return True
        if state.mfa_enabled_at is None:
            return enforced
        return not _verified(user.id, state)
    except Exception:
        db.session.rollback()
        current_app.logger.warning("mfa_check_failed_closed")
        return True


def gate_request():
    """before_request: runs after session expiry and ahead of any hook with side effects."""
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
        # The destination stays server-side in the signed session, path only:
        # no query string and no route with URL variables (tokens, ids), so
        # nothing sensitive travels in the redirect, the logs or the Referer.
        target = request.path
        if not request.view_args and safe_auth_next(target, default="") == target:
            session[NEXT_KEY] = target
        else:
            session.pop(NEXT_KEY, None)
        return redirect("/mfa")
    response = jsonify({"error": "Se requiere la verificación en dos pasos.",
                        "code": "mfa_required", "redirect_to": "/mfa"})
    response.status_code = 403
    return response


def take_next() -> str:
    return safe_auth_next(session.pop(NEXT_KEY, None))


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


def _live(expected_version: int):
    """Conditions every web-initiated MFA write re-checks when it applies."""
    return (User.role == "admin", User.is_active.is_(True),
            User.session_version == expected_version)


def consume_totp(user_id: int, code, expected_version: int) -> bool:
    """Accept a code from the active device once; its time step is then spent."""
    state = _state(user_id)
    secret = _decrypt_secret(user_id, state.mfa_secret_encrypted) if state else None
    step = _matching_step(secret, code) if secret else None
    if step is None:
        return False
    accepted = _update(
        user_id, *_live(expected_version),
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


def consume_recovery_code(user_id: int, code, expected_version: int) -> bool:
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
            spent = _update(user_id, *_live(expected_version),
                            User.mfa_recovery_hashes == state.mfa_recovery_hashes,
                            mfa_recovery_hashes=remaining)
            db.session.commit()
            return bool(spent)
    return False


# ── operator code ("grant") ───────────────────────────────────────────────────

def _grant_digest(grant, reference: str = "") -> str | None:
    if not isinstance(grant, str) or not 20 <= len(grant) <= 128 or not grant.isascii():
        return None
    return hashlib.sha256(f"grant-v2\0{grant}\0{reference}".encode()).hexdigest()


def matching_grant(state, grant, lid: str | None) -> str | None:
    """The stored digest this grant opens for this login, or None.

    A code issued for a session reference only works in that login. An
    unbound code only works for an account that can reauthenticate with a
    password; a Google-only account never accepts one.
    """
    if state is None or not state.mfa_grant_hash or not state.mfa_grant_expires_at:
        return None
    if state.mfa_grant_expires_at < _now():
        return None
    candidates = []
    if lid is not None:
        candidates.append(_grant_digest(grant, session_reference(lid)))
    if state.password_hash is not None:
        candidates.append(_grant_digest(grant))
    found = None
    for digest in candidates:
        if digest and hmac.compare_digest(digest.encode(), state.mfa_grant_hash.encode()):
            found = digest
    return found


def _grant_live(digest: str):
    return (User.mfa_grant_hash == digest, User.mfa_grant_expires_at >= _now())


def issue_grant(user_id: int, reference: str | None = None) -> str:
    """Issue a one-time operator code; a Google-only account needs a session reference."""
    if reference is not None:
        reference = _normalise_reference(reference)
        if reference is None:
            raise ValueError("The session reference is not valid.")
    grant = secrets.token_urlsafe(24)
    conditions = [User.role == "admin", User.is_active.is_(True)]
    if reference is None:
        # Checked in the same statement: the account cannot lose its password in between.
        conditions.append(User.password_hash.is_not(None))
    changed = _update(user_id, *conditions,
                      mfa_grant_hash=_grant_digest(grant, reference or ""),
                      mfa_grant_expires_at=_now() + GRANT_TTL,
                      mfa_pending_secret_encrypted=None,
                      mfa_failed_count=0, mfa_locked_until=None)
    db.session.commit()
    if not changed:
        raise ValueError("The account does not exist, is inactive, is not an administrator, "
                         "or signs in only with Google and needs --session-ref.")
    log_event("mfa_grant_issued", "operator", user_id)
    return grant


# ── enrolment ─────────────────────────────────────────────────────────────────

def _binding(user_id: int, digest: str, lid: str, version: int) -> str:
    return _mac(b"mfa-enrolment-binding-v1", f"{user_id}\0{digest}\0{lid}\0{version}")


def begin_enrolment(user_id: int, email: str, *, digest: str, lid: str,
                    expected_version: int, current_secret) -> tuple[str, str] | None:
    """Store a pending factor bound to this grant, login and session version."""
    secret = pyotp.random_base32()
    pending = _encrypt_pending(user_id, _binding(user_id, digest, lid, expected_version), secret)
    device = (User.mfa_secret_encrypted == current_secret if current_secret
              else User.mfa_enabled_at.is_(None))
    changed = _update(user_id, *_live(expected_version), *_grant_live(digest), device,
                      mfa_pending_secret_encrypted=pending)
    db.session.commit()
    if not changed:
        return None
    log_event("mfa_enrolment_started", "ok", user_id)
    return secret, pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)


def finish_enrolment(user_id: int, grant, code, *, lid: str | None,
                     expected_version: int) -> list[str] | None:
    """Activate the pending factor and spend the grant, atomically.

    Succeeds only for the grant, login and session version the pending factor
    was bound to, and only if none of them changed before this UPDATE applies.
    The account's session version becomes exactly expected_version + 1.
    """
    state = _state(user_id)
    if state is None or lid is None or state.session_version != expected_version:
        return None
    digest = matching_grant(state, grant, lid)
    if digest is None:
        return None
    secret = _decrypt_pending(user_id, _binding(user_id, digest, lid, expected_version),
                              state.mfa_pending_secret_encrypted)
    step = _matching_step(secret, code) if secret else None
    if step is None:
        return None
    plain, hashed = _new_recovery_codes()
    replacing = state.mfa_enabled_at is not None
    changed = _update(
        user_id, *_live(expected_version), *_grant_live(digest),
        User.mfa_pending_secret_encrypted == state.mfa_pending_secret_encrypted,
        mfa_secret_encrypted=_encrypt_secret(user_id, secret),
        mfa_pending_secret_encrypted=None,
        mfa_enabled_at=_now(), mfa_last_used_step=step, mfa_recovery_hashes=hashed,
        mfa_grant_hash=None, mfa_grant_expires_at=None,
        mfa_failed_count=0, mfa_locked_until=None,
        session_version=expected_version + 1,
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

def _write_private(path: str, text: str) -> None:
    """Create a new file readable only by its owner; never overwrite."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text + "\n")


def register_cli(app):
    def command(name, help_text, *extra):
        def decorator(action):
            def run(user_id, **options):
                if not identity_schema_ready():
                    raise click.ClickException("Apply migration d6e7f8a9b0c1 first.")
                action(user_id, **options)
            run = click.option("--user-id", required=True, type=click.IntRange(min=1))(run)
            for option in extra:
                run = option(run)
            return app.cli.command(name, help=help_text)(run)
        return decorator

    def require(ok):
        if not ok:
            raise click.ClickException("User not found.")

    @command(
        "mfa-issue-code",
        "Issue a one-time code (15 min) to enrol or replace an admin's MFA. "
        "Shown only on an interactive terminal, or written to a new 0600 file.",
        click.option("--session-ref", default=None,
                     help="Session reference shown on /mfa; required for Google-only accounts."),
        click.option("--output-file", default=None, type=click.Path(dir_okay=False),
                     help="Write the code to this new file (mode 0600) instead of the terminal."),
    )
    def _issue(user_id, session_ref=None, output_file=None):
        try:
            _key()
        except MfaUnavailable:
            raise click.ClickException(
                "MFA_ENCRYPTION_KEY is missing, invalid or equal to SECRET_KEY.") from None
        # Refuse before issuing anything: a code printed to a pipe ends up in logs.
        if output_file is None and not sys.stdout.isatty():
            raise click.ClickException(
                "Refusing to print the code to a non-interactive output. "
                "Run it in a private terminal or use --output-file.")
        if output_file is not None and os.path.lexists(output_file):
            raise click.ClickException("The output file already exists.")
        try:
            grant = issue_grant(user_id, session_ref)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from None
        if output_file is not None:
            _write_private(output_file, grant)
            click.echo("One-time code written. Deliver it privately, then delete the file.")
            return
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
