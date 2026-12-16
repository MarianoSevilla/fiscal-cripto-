"""HTTP boundary for administrator MFA. Policy and storage live in mfa.py."""
from flask import Blueprint, abort, jsonify, request, send_from_directory, session
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.orm.attributes import set_committed_value

import mfa
from models import identity_schema_ready
from security_events import log_event


def create_mfa_blueprint(limiter, stamp_login_session):
    bp = Blueprint("mfa", __name__)

    def error(message, status=400):
        return jsonify({"error": message}), status

    def admin_id():
        if getattr(current_user, "role", None) != "admin":
            log_event("privileged_access_denied", "role", current_user.id)
            abort(404)
        return current_user.id

    def expected_version():
        # The version this request's cookie authenticated with (checked by load_user).
        return int(getattr(current_user, "session_version", 0) or 0)

    def unavailable():
        return error("La verificación en dos pasos no está disponible. Contacta con el responsable técnico.", 503)

    def locked():
        return error("Demasiados intentos. Espera 15 minutos antes de volver a intentarlo.", 429)

    def stale():
        return error("Tu sesión ya no es válida. Vuelve a iniciar sesión.", 401)

    @bp.after_request
    def no_store(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @bp.get("/mfa")
    @limiter.limit("120 per hour", override_defaults=True)
    @login_required
    def page():
        admin_id()
        return send_from_directory("static", "mfa_apple.html")

    @bp.get("/api/mfa/status")
    @limiter.limit("120 per hour", override_defaults=True)
    @login_required
    def status():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        state, lid = mfa._state(user_id), mfa.login_id()
        try:
            reference = mfa.session_reference(lid) if lid else None
        except mfa.MfaUnavailable:
            return unavailable()
        return jsonify({
            "enrolled": state.mfa_enabled_at is not None,
            "verified": mfa._verified(user_id, state),
            "password_account": state.password_hash is not None,
            # Not a secret: the operator needs it to issue a code for this login.
            "session_reference": reference,
        })

    @bp.post("/api/mfa/verify")
    @limiter.limit("20 per 15 minutes", override_defaults=True)
    @login_required
    def verify():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        if mfa.login_id() is None:
            return stale()
        data = request.get_json(silent=True) or {}
        code, version = data.get("code"), expected_version()
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            if mfa.consume_totp(user_id, code, version):
                event = "mfa_verified"
            elif mfa.consume_recovery_code(user_id, code, version):
                event = "mfa_recovery_used"
            else:
                log_event("mfa_failed", "bad_code", user_id)
                return error("El código no es válido.", 401)
            mfa.clear_attempts(user_id)
            if not mfa.mark_session(user_id):
                return stale()
        except mfa.MfaUnavailable:
            return unavailable()
        log_event(event, "ok", user_id)
        return jsonify({"redirect_to": mfa.take_next()})

    @bp.post("/api/mfa/enroll/start")
    @limiter.limit("10 per 15 minutes", override_defaults=True)
    @login_required
    def enroll_start():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        lid, version = mfa.login_id(), expected_version()
        if lid is None:
            return stale()
        data = request.get_json(silent=True) or {}
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            state = mfa._state(user_id)
            if not mfa.cookie_matches(user_id, state):
                return stale()
            digest = mfa.matching_grant(state, data.get("grant"), lid)
            if digest is None:
                log_event("mfa_failed", "bad_grant", user_id)
                return error("El código de autorización no es válido, ha caducado "
                             "o no corresponde a esta sesión.", 401)
            if state.password_hash is not None:
                password = data.get("password")
                if not (isinstance(password, str) and current_user.check_password(password)):
                    log_event("mfa_failed", "bad_reauth", user_id)
                    return error("La contraseña no es correcta.", 401)
            # A Google-only account reaches this point only with a code issued
            # by the operator for this login's session reference: that is its
            # reauthentication (Google offers no verifiable proof of one).
            replacing = state.mfa_enabled_at is not None
            if replacing and not mfa.consume_totp(user_id, data.get("code"), version):
                log_event("mfa_failed", "bad_code", user_id)
                return error("Para sustituir el dispositivo hace falta un código válido del dispositivo actual.", 401)
            started = mfa.begin_enrolment(
                user_id, current_user.email, digest=digest, lid=lid, expected_version=version,
                current_secret=state.mfa_secret_encrypted if replacing else None)
        except mfa.MfaUnavailable:
            return unavailable()
        if started is None:
            log_event("mfa_failed", "bad_grant", user_id)
            return error("La autorización ya no es válida. Solicita otra.", 401)
        mfa.clear_attempts(user_id)
        secret, uri = started
        return jsonify({"secret": secret, "uri": uri})

    @bp.post("/api/mfa/enroll/confirm")
    @limiter.limit("10 per 15 minutes", override_defaults=True)
    @login_required
    def enroll_confirm():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        lid, version = mfa.login_id(), expected_version()
        if lid is None:
            return stale()
        data = request.get_json(silent=True) or {}
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            codes = mfa.finish_enrolment(user_id, data.get("grant"), data.get("code"),
                                         lid=lid, expected_version=version)
        except mfa.MfaUnavailable:
            return unavailable()
        if codes is None:
            log_event("mfa_failed", "bad_code", user_id)
            return error("No se ha podido confirmar. Revisa el código de la aplicación o solicita otra autorización.", 401)
        # Activation revoked every earlier cookie, including this one. The new
        # cookie carries exactly the version this UPDATE wrote, never a re-read
        # one: if a revocation lands after it, the new cookie is already dead.
        user = current_user._get_current_object()
        set_committed_value(user, "session_version", version + 1)
        logout_user()
        session.clear()
        login_user(user, remember=False)
        stamp_login_session()
        signed_in = mfa.mark_session(user_id)
        if not signed_in:
            logout_user()
            session.clear()
        return jsonify({"recovery_codes": codes, "signed_in": signed_in})

    @bp.post("/api/logout-all")
    @limiter.limit("10 per hour", override_defaults=True)
    @login_required
    def logout_all():
        if not identity_schema_ready():
            return error("Esta función todavía no está disponible.", 503)
        mfa.revoke_sessions(current_user.id, "logout_all")
        logout_user()
        return jsonify({"message": "Se han cerrado todas las sesiones."})

    return bp
