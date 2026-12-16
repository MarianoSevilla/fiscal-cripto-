"""PR1 administrator MFA in a real browser: real Flask, temporary SQLite, Chromium.

Loopback only: every request to another host is aborted. Synthetic accounts,
no provider, no email, no Railway. Runs in the browser-navigation CI job, or
locally with IDENTITY_MFA_BROWSER_LOCAL=1.

Covers, through the real pages and their JavaScript:
  * password admin: login -> forced /mfa -> operator code + password ->
    authenticator key -> first code -> recovery codes -> admin access;
  * the destination after MFA is the path asked for, without its query string,
    and no grant, secret, code, login id or query token appears in any URL;
  * a later login verifies with a TOTP code, another with a recovery code;
  * device replacement from a verified session (operator code + password +
    current device code), after which the old device and the old recovery
    codes are rejected and the new device opens a session;
  * a Google-only admin sees its session reference and no password field;
  * no page errors and no horizontal overflow at 375 and 1280 px.
"""
import os
import secrets
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

import pyotp
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

if os.environ.get("FLASK_ENV") != "testing":
    raise RuntimeError("MFA browser test requires FLASK_ENV=testing")
if not (os.environ.get("GITHUB_ACTIONS") == "true"
        or os.environ.get("IDENTITY_MFA_BROWSER_LOCAL") == "1"):
    raise RuntimeError("MFA browser test: GitHub CI or IDENTITY_MFA_BROWSER_LOCAL=1 only")
if os.environ.get("DATABASE_URL") or any(k.startswith("RAILWAY_") for k in os.environ):
    raise RuntimeError("MFA browser test refuses DATABASE_URL and Railway variables")

APP_DIR = Path(__file__).resolve().parents[1]
PASSWORD = "synthetic browser passphrase"
QUERY_TOKEN = "browser-query-token-" + secrets.token_hex(4)
WIDTHS = (375, 1280)


@contextmanager
def real_flask():
    from cryptography.fernet import Fernet
    with TemporaryDirectory(prefix="mfa-browser-") as tmp:
        os.environ.update({
            "DATABASE_URL": "sqlite:///" + str(Path(tmp) / "mfa_browser.sqlite"),
            "SECRET_KEY": "mfa-browser-fixture-key-not-a-real-secret",
            "MFA_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "ADMIN_EMAILS": "", "FISCAL_ADVISOR_EMAILS": "", "RESEND_API_KEY": "",
            "GOOGLE_CLIENT_ID": "", "GOOGLE_CLIENT_SECRET": "",
            "MPLCONFIGDIR": str(Path(tmp) / "mpl"),
        })
        sys.path.insert(0, str(APP_DIR))
        from app import app, db, limiter
        assert app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///")
        assert not app.config["SESSION_COOKIE_SECURE"]
        app.config.update(TESTING=True, RATELIMIT_ENABLED=False, MFA_ENFORCEMENT=True)
        limiter.enabled = False
        with app.app_context():
            db.create_all()
        server = make_server("127.0.0.1", 0, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield app, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            with app.app_context():
                db.session.remove()
                db.drop_all()


def make_admin(app, email, google_id=None):
    from datetime import datetime
    from models import User, db
    with app.app_context():
        user = User(email=email, role="admin", is_active=True, google_id=google_id,
                    email_verified_at=datetime.utcnow())
        if google_id is None:
            user.set_password(PASSWORD)
        db.session.add(user)
        db.session.commit()
        return user.id


def issue_grant(app, user_id, reference=None):
    import mfa
    with app.app_context():
        return mfa.issue_grant(user_id, reference)


def forget_step(app, user_id):
    from models import User, db
    with app.app_context():
        db.session.execute(db.update(User).where(User.id == user_id).values(mfa_last_used_step=None))
        db.session.commit()


class Browser:
    def __init__(self, playwright, origin):
        self.browser = playwright.chromium.launch()
        self.origin = origin
        self.urls, self.errors = [], []

    def context(self, width):
        context = self.browser.new_context(viewport={"width": width, "height": 900})

        def route(r):
            if urlsplit(r.request.url).hostname == "127.0.0.1":
                r.continue_()
            else:
                r.abort()

        context.route("**/*", route)
        page = context.new_page()
        # Every request, redirects included (routes do not see redirected requests).
        page.on("request", lambda request: self.urls.append(request.url))
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        return context, page

    def close(self):
        self.browser.close()


def at(page, origin, path):
    page.wait_for_url(origin + path, timeout=15000)
    assert page.url == origin + path, page.url


def no_overflow(page, width, label):
    scroll = page.evaluate("document.documentElement.scrollWidth")
    assert scroll <= width + 2, (label, width, scroll)


def login_through_ui(page, origin, email):
    # Asking for an admin page with a sensitive-looking query first.
    page.goto(f"{origin}/stats?token={QUERY_TOKEN}")
    page.wait_for_selector("#authEmail")
    page.fill("#authEmail", email)
    page.fill("#authPassword", PASSWORD)
    page.click("#authSubmit")
    at(page, origin, "/mfa")


def is_admin(page):
    return page.evaluate("fetch('/api/me',{credentials:'same-origin'}).then(r=>r.json())"
                         ".then(d=>!!(d.user&&d.user.is_admin))")


def password_admin_flow(app, origin, browser, width):
    email = f"browser-admin-{width}@example.invalid"
    user_id = make_admin(app, email)
    grant = issue_grant(app, user_id)
    secrets_seen = [grant]

    context, page = browser.context(width)
    login_through_ui(page, origin, email)
    page.wait_for_selector("#mfaStart:not([hidden])")
    assert page.is_visible("#mfaPassword") and not page.is_visible("#mfaCurrent")
    assert page.is_visible("#mfaReference")
    no_overflow(page, width, "enrol start")
    page.fill("#mfaGrant", grant)
    page.fill("#mfaPassword", PASSWORD)
    page.click("#mfaStart button[type=submit]")
    page.wait_for_selector("#mfaConfirm:not([hidden])")
    secret = page.input_value("#mfaSecret")
    assert len(secret) >= 16
    assert page.input_value("#mfaGrant") == "" and page.input_value("#mfaPassword") == ""
    secrets_seen.append(secret)
    no_overflow(page, width, "enrol confirm")
    page.fill("#mfaFirstCode", pyotp.TOTP(secret).now())
    page.click("#mfaConfirm button[type=submit]")
    page.wait_for_selector("#mfaRecovery:not([hidden])")
    recovery = page.locator("#mfaRecoveryList code").all_inner_texts()
    assert len(recovery) == 10, recovery
    secrets_seen += recovery
    assert page.get_attribute("#mfaContinue", "href") == "/dashboard"
    assert page.input_value("#mfaSecret") == ""
    no_overflow(page, width, "recovery codes")
    assert is_admin(page)
    context.close()

    # A later login: TOTP, back to the requested path without its query.
    forget_step(app, user_id)
    context, page = browser.context(width)
    login_through_ui(page, origin, email)
    page.wait_for_selector("#mfaVerify:not([hidden])")
    assert not is_admin(page)
    code = pyotp.TOTP(secret).now()
    secrets_seen.append(code)
    page.fill("#mfaCode", code)
    page.click("#mfaVerify button[type=submit]")
    at(page, origin, "/stats")
    assert is_admin(page)
    context.close()

    # Another login: a recovery code opens it once.
    context, page = browser.context(width)
    login_through_ui(page, origin, email)
    page.wait_for_selector("#mfaVerify:not([hidden])")
    page.fill("#mfaCode", recovery[0])
    page.click("#mfaVerify button[type=submit]")
    at(page, origin, "/stats")
    assert is_admin(page)

    # Device replacement from this verified session: operator code + password
    # + a current code from the old device, then the new device's first code.
    page.goto(origin + "/mfa")
    page.wait_for_selector("#mfaReplace:not([hidden])")
    page.click("#mfaReplace")
    page.wait_for_selector("#mfaStart:not([hidden])")
    assert page.is_visible("#mfaPassword") and page.is_visible("#mfaCurrent")
    no_overflow(page, width, "replace start")
    new_grant = issue_grant(app, user_id)
    forget_step(app, user_id)
    old_code = pyotp.TOTP(secret).now()
    secrets_seen += [new_grant, old_code]
    page.fill("#mfaGrant", new_grant)
    page.fill("#mfaPassword", PASSWORD)
    page.fill("#mfaCurrent", old_code)
    page.click("#mfaStart button[type=submit]")
    page.wait_for_selector("#mfaConfirm:not([hidden])")
    new_secret = page.input_value("#mfaSecret")
    assert new_secret and new_secret != secret
    secrets_seen.append(new_secret)
    page.fill("#mfaFirstCode", pyotp.TOTP(new_secret).now())
    page.click("#mfaConfirm button[type=submit]")
    page.wait_for_selector("#mfaRecovery:not([hidden])")
    new_recovery = page.locator("#mfaRecoveryList code").all_inner_texts()
    assert len(new_recovery) == 10 and not set(new_recovery) & set(recovery)
    secrets_seen += new_recovery
    assert is_admin(page)
    context.close()

    # The old device and the old recovery codes no longer open a session.
    forget_step(app, user_id)
    context, page = browser.context(width)
    login_through_ui(page, origin, email)
    page.wait_for_selector("#mfaVerify:not([hidden])")
    for rejected in (pyotp.TOTP(secret).now(), recovery[1]):
        page.fill("#mfaCode", rejected)
        page.click("#mfaVerify button[type=submit]")
        page.wait_for_selector("#mfaError:not([hidden])")
        assert page.url == origin + "/mfa" and not is_admin(page)
    forget_step(app, user_id)
    new_code = pyotp.TOTP(new_secret).now()
    secrets_seen.append(new_code)
    page.fill("#mfaCode", new_code)
    page.click("#mfaVerify button[type=submit]")
    at(page, origin, "/stats")
    assert is_admin(page)
    context.close()
    return secrets_seen


def google_admin_flow(app, origin, browser, width):
    from models import User, db
    user_id = make_admin(app, f"browser-google-{width}@example.invalid", google_id=f"sub-{width}")
    with app.app_context():
        identity = db.session.get(User, user_id).get_id()
    login_id = secrets.token_urlsafe(32)
    with app.test_client() as client:
        with client.session_transaction() as sess:
            now = int(time.time())
            sess.update({"_user_id": identity, "_fresh": True, "auth_started_at": now,
                         "auth_last_activity_at": now, "auth_login_id": login_id})
        cookie = client.get_cookie(app.config.get("SESSION_COOKIE_NAME", "session")).value
    context, page = browser.context(width)
    context.add_cookies([{"name": app.config.get("SESSION_COOKIE_NAME", "session"),
                          "value": cookie, "url": origin, "httpOnly": True, "sameSite": "Lax"}])
    page.goto(origin + "/dashboard")
    at(page, origin, "/mfa")
    page.wait_for_selector("#mfaStart:not([hidden])")
    assert not page.is_visible("#mfaPassword")
    text = page.inner_text("#mfaReference")
    reference = text.split(": ", 1)[1].split(".", 1)[0]
    assert len(reference) == 9 and reference[4] == "-", text
    no_overflow(page, width, "google reference")
    # A code bound to this login's reference starts the enrolment.
    page.fill("#mfaGrant", issue_grant(app, user_id, reference))
    page.click("#mfaStart button[type=submit]")
    page.wait_for_selector("#mfaConfirm:not([hidden])")
    context.close()
    return [login_id]


def main():
    with real_flask() as (app, origin), sync_playwright() as playwright:
        browser = Browser(playwright, origin)
        sensitive = []
        try:
            for width in WIDTHS:
                sensitive += password_admin_flow(app, origin, browser, width)
                sensitive += google_admin_flow(app, origin, browser, width)
        finally:
            browser.close()
        assert not browser.errors, browser.errors
        # The only URL allowed to carry the query token is the one typed first.
        leaked = [u for u in browser.urls
                  if (QUERY_TOKEN in u and urlsplit(u).path != "/stats")
                  or (urlsplit(u).path == "/mfa" and urlsplit(u).query)
                  or any(s and s in u for s in sensitive)]
        assert not leaked, leaked
        assert any(u.endswith("/mfa") for u in browser.urls)
        print(f"MFA_BROWSER_OK widths={WIDTHS} requests={len(browser.urls)}")


if __name__ == "__main__":
    main()
