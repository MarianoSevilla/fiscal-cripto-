"""HTTP boundary for administrator MFA. Policy and storage live in mfa.py."""
import time

from flask import Blueprint, abort, jsonify, request, send_from_directory, session
from flask_login import current_user, login_required, login_user, logout_user

import mfa
from auth_flow import safe_auth_next
from models import User, db, identity_schema_ready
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

    def unavailable():
        return error("La verificación en dos pasos no está disponible. Contacta con el responsable técnico.", 503)

    def locked():
        return error("Demasiados intentos. Espera 15 minutos antes de volver a intentarlo.", 429)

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
        state = mfa._state(user_id)
        return jsonify({
            "enrolled": state.mfa_enabled_at is not None,
            "verified": mfa.session_is_verified(current_user),
            "password_account": current_user.password_hash is not None,
        })

    @bp.post("/api/mfa/verify")
    @limiter.limit("20 per 15 minutes", override_defaults=True)
    @login_required
    def verify():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        data = request.get_json(silent=True) or {}
        code = data.get("code")
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            if mfa.consume_totp(user_id, code):
                event = "mfa_verified"
            elif mfa.consume_recovery_code(user_id, code):
                event = "mfa_recovery_used"
            else:
                log_event("mfa_failed", "bad_code", user_id)
                return error("El código no es válido.", 401)
        except mfa.MfaUnavailable:
            return unavailable()
        mfa.clear_attempts(user_id)
        mfa.mark_session(current_user)
        log_event(event, "ok", user_id)
        return jsonify({"redirect_to": safe_auth_next(data.get("next"))})

    @bp.post("/api/mfa/enroll/start")
    @limiter.limit("10 per 15 minutes", override_defaults=True)
    @login_required
    def enroll_start():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        data = request.get_json(silent=True) or {}
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            state = mfa._state(user_id)
            if not mfa.grant_is_valid(state, data.get("grant")):
                log_event("mfa_failed", "bad_grant", user_id)
                return error("El código de autorización no es válido o ha caducado.", 401)
            if current_user.password_hash is not None:
                password = data.get("password")
                reauthenticated = isinstance(password, str) and current_user.check_password(password)
                message = "La contraseña no es correcta."
            else:
                started = session.get("auth_started_at")
                reauthenticated = (type(started) is int
                                   and 0 <= time.time() - started <= mfa.FRESH_LOGIN_SECONDS)
                message = "Cierra sesión, vuelve a entrar con Google y repite el alta en menos de 10 minutos."
            if not reauthenticated:
                log_event("mfa_failed", "bad_reauth", user_id)
                return error(message, 401)
            if state.mfa_enabled_at is not None and not mfa.consume_totp(user_id, data.get("code")):
                log_event("mfa_failed", "bad_code", user_id)
                return error("Para sustituir el dispositivo hace falta un código válido del dispositivo actual.", 401)
            secret, uri = mfa.begin_enrolment(user_id, current_user.email)
        except mfa.MfaUnavailable:
            return unavailable()
        mfa.clear_attempts(user_id)
        return jsonify({"secret": secret, "uri": uri})

    @bp.post("/api/mfa/enroll/confirm")
    @limiter.limit("10 per 15 minutes", override_defaults=True)
    @login_required
    def enroll_confirm():
        user_id = admin_id()
        if not identity_schema_ready():
            return unavailable()
        data = request.get_json(silent=True) or {}
        try:
            mfa._key()
            if not mfa.reserve_attempt(user_id):
                return locked()
            codes = mfa.finish_enrolment(user_id, data.get("grant"), data.get("code"))
        except mfa.MfaUnavailable:
            return unavailable()
        if codes is None:
            log_event("mfa_failed", "bad_code", user_id)
            return error("No se ha podido confirmar. Revisa el código de la aplicación o solicita otra autorización.", 401)
        # Activation revoked every earlier cookie, including this one. Issue a new one.
        db.session.expire_all()
        user = db.session.get(User, user_id)
        logout_user()
        session.clear()
        login_user(user, remember=False)
        stamp_login_session()
        mfa.mark_session(user)
        return jsonify({"recovery_codes": codes})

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
