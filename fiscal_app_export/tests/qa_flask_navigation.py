"""End-to-end de navegación/roles contra Flask real, sólo en CI aislado.

- No se modifica app.py ni la autenticación de producción.
- La base de datos SQLite se crea en TemporaryDirectory, con cuentas .invalid.
- Flask escucha únicamente en 127.0.0.1 sobre un puerto efímero.
- Las cookies se obtienen del test_client oficial, no de rutas auxiliares.
- No se leen secretos, Railway, Postgres, Resend ni archivos de usuarios.
"""
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

APP_DIR = Path(__file__).resolve().parents[1]

ROUTES = (
    "/", "/como-funciona", "/faq", "/contacto",
    "/dashboard", "/account", "/uso", "/admin/asesoramiento",
    "/stats", "/mis-solicitudes-fiscales", "/admin/contactos", "/admin/recursos", "/admin/comunicaciones",
)
PRIVATE_PAGES = (
    "/dashboard", "/account", "/uso", "/admin/asesoramiento", "/stats",
    "/mis-solicitudes-fiscales", "/admin/contactos", "/admin/recursos", "/admin/comunicaciones",
)
ROLES = ("visitante", "usuario", "asesor", "administrador")
WIDTHS = (320, 375, 768, 1024, 1280)


def expected_http(role, path):
    if path in ("/", "/como-funciona", "/faq", "/contacto"):
        return 200
    if role == "visitante":
        return 302
    if path in ("/dashboard", "/account"):
        return 200
    if path == "/uso":
        return 200 if role == "administrador" else 404
    if path in ("/admin/asesoramiento", "/admin/recursos"):
        return 200 if role in ("asesor", "administrador") else 302
    if path in ("/stats", "/admin/contactos"):
        return 200 if role == "administrador" else 302
    if path in ("/mis-solicitudes-fiscales", "/admin/comunicaciones"):
        return 200 if role == "administrador" else 404
    raise AssertionError(path)


@contextmanager
def real_flask():
    # Hacer imposible utilizar por error el almacén de datos externo.
    with TemporaryDirectory(prefix="ms-responsive-flask-") as tmp:
        os.environ["FLASK_ENV"] = "testing"
        os.environ["DATABASE_URL"] = "sqlite:///" + str(Path(tmp) / "only_fixture.sqlite")
        os.environ["SECRET_KEY"] = "ci-fixture-only-session-key-not-a-real-secret"
        os.environ["ADMIN_EMAILS"] = ""
        os.environ["FISCAL_ADVISOR_EMAILS"] = ""
        os.environ["RESEND_API_KEY"] = ""
        os.environ["ENABLE_ADVISORY_UPLOADS"] = "false"
        os.environ["ENABLE_ADVISORY_STATUS_EMAILS"] = "false"
        sys.path.insert(0, str(APP_DIR))
        from app import app as flask_app, db, limiter
        from models import User

        assert flask_app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///")
        assert not flask_app.config["SESSION_COOKIE_SECURE"]
        flask_app.config.update(TESTING=True, RATELIMIT_ENABLED=False)
        # Flask-Limiter ya se inicializó durante la importación del módulo:
        # deshabilitar sólo el objeto de esta instancia temporal de CI.
        limiter.enabled = False

        identities = {}
        with flask_app.app_context():
            db.create_all()
            for name, role in (
                ("usuario", "user"),
                ("asesor", "fiscal_advisor"),
                ("administrador", "admin"),
            ):
                u = User(
                    email=name + "@example.invalid",
                    full_name="Usuario ficticio " + name,
                    role=role,
                    is_active=True,
                )
                db.session.add(u)
                db.session.flush()
                identities[name] = u.id
            db.session.commit()

        server = make_server("127.0.0.1", 0, flask_app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield flask_app, identities, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            with flask_app.app_context():
                db.session.remove()
                db.drop_all()


def flask_cookie(app, user_id):
    if user_id is None:
        return None
    from models import User, db
    with app.app_context():
        identity = db.session.get(User, user_id).get_id()
    with app.test_client() as client:
        with client.session_transaction() as session:
            session["_user_id"] = identity
            session["_fresh"] = True
            from time import time
            session["auth_started_at"] = int(time())
            session["auth_last_activity_at"] = int(time())
        cookie = client.get_cookie(app.config.get("SESSION_COOKIE_NAME", "session"))
        assert cookie, "Cookie de sesión no creada en test_client"
        return cookie.value


def check_back_end(app, identities):
    total = 0
    for role in ROLES:
        with app.test_client() as client:
            if role != "visitante":
                from models import User, db
                with app.app_context():
                    identity = db.session.get(User, identities[role]).get_id()
                with client.session_transaction() as session:
                    session["_user_id"] = identity
                    session["_fresh"] = True
                    from time import time
                    session["auth_started_at"] = int(time())
                    session["auth_last_activity_at"] = int(time())
            resp = client.get("/api/me")
            assert resp.status_code == 200
            user = resp.json.get("user")
            if role == "visitante":
                assert user is None
                # Cliente realmente anónimo de un contexto Flask aislado.
                unauth = client.post(
                    "/api/binance/diagnostico-pdf",
                    json={"token": "falso"},
                    follow_redirects=False,
                )
                assert unauth.status_code in (302, 401, 403), (
                    "El PDF diagnóstico exige autenticación", unauth.status_code
                )
            else:
                assert user["email"].endswith("@example.invalid")
                assert user["is_admin"] == (role == "administrador")
                assert user["credits_admin"] == (role == "administrador")
                assert user["is_fiscal_advisor"] == (role in ("asesor", "administrador"))
            total += 1
            for path in ROUTES:
                response = client.get(path, follow_redirects=False)
                want = expected_http(role, path)
                assert response.status_code == want, (
                    role, path, response.status_code, want
                )
                if want == 302:
                    location = response.headers.get("Location", "")
                    assert location.startswith(("/login/", "/dashboard")), (
                        role, path, location
                    )
                total += 1
    return total


def restrict_network(route):
    parsed = urlsplit(route.request.url)
    if parsed.hostname == "127.0.0.1":
        route.continue_()
    else:
        route.abort()


def check_browsers(app, identities, origin):
    total = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for role in ROLES:
                for width in WIDTHS:
                    context = browser.new_context(
                        viewport={"width": width, "height": 812}
                    )
                    context.route("**/*", restrict_network)
                    cookie = flask_cookie(app, identities.get(role))
                    if cookie is not None:
                        context.add_cookies([{
                            "name": app.config.get("SESSION_COOKIE_NAME", "session"),
                            "value": cookie,
                            "url": origin,
                            "httpOnly": True,
                            "sameSite": "Lax",
                        }])
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    try:
                        r = page.goto(origin + "/dashboard" if role != "visitante" else origin,
                                      wait_until="domcontentloaded")
                        assert r and r.status == 200, (role,width,r.status if r else None)
                        page.locator("#snavSkeleton.snav-hidden").wait_for(state="attached")
                        payload = page.evaluate("""async () => {
                          const r=await fetch('/api/me',{credentials:'include'});
                          return r.json();
                        }""")
                        actual = payload["user"]
                        assert (actual is not None) == (role != "visitante"), (
                            role, width, payload
                        )

                        toggle = page.locator("#snavMenuToggle")
                        assert toggle.is_visible() == (width <= 1200), (role,width)
                        if width <= 1200:
                            toggle.click()
                            menu = page.locator("#snavMobileMenu")
                        else:
                            if role == "visitante":
                                menu = page.locator(".snav-right")
                            else:
                                page.locator("#snavAvatar").click()
                                menu = page.locator("#snavDropdown")
                        assert menu.is_visible(), (role,width)
                        assert (menu.locator('a[href="/dashboard"]:visible').count() > 0) == (
                            role != "visitante"
                        ), (role,width,"dashboard")
                        assert (menu.locator('a[href="/uso"]:visible').count() > 0) == (
                            role == "administrador"
                        ), (role,width,"uso")
                        assert (menu.locator('a[href="/admin/asesoramiento"]:visible').count() > 0) == (
                            role in ("asesor","administrador")
                        ), (role,width,"advisor")
                        assert (menu.locator('a[href="/stats"]:visible').count() > 0) == (
                            role == "administrador"
                        ), (role,width,"stats")
                        assert (menu.locator('a[href="/mis-solicitudes-fiscales"]:visible').count() > 0) == (
                            role == "administrador"
                        ), (role,width,"requests")
                        if role == "visitante":
                            assert menu.locator('a[href="/signup/"]:visible').count() == 1
                        total += 1
                    finally:
                        context.close()

            # Páginas privadas servidas por Flask real, no por servidor estático.
            for role in ("usuario","asesor","administrador"):
                context = browser.new_context(viewport={"width":375,"height":812})
                context.route("**/*", restrict_network)
                context.add_cookies([{
                    "name": app.config.get("SESSION_COOKIE_NAME", "session"),
                    "value": flask_cookie(app, identities[role]),
                    "url": origin,
                    "httpOnly": True,
                    "sameSite":"Lax",
                }])
                try:
                    for path in PRIVATE_PAGES:
                        if expected_http(role,path) != 200:
                            continue
                        page = context.new_page()
                        page.set_default_timeout(12000)
                        try:
                            resp = page.goto(origin + path,wait_until="domcontentloaded")
                            assert resp and resp.status == 200, (role,path)
                            page.locator("#snavSkeleton.snav-hidden").wait_for(state="attached")
                            assert page.locator("#snavMenuToggle").is_visible(), (
                                role,path,"falta menú"
                            )
                            page.locator("#snavMenuToggle").click()
                            assert page.locator("#snavMobileMenu").is_visible(), (
                                role,path,"menú no abre"
                            )
                            total += 1
                        finally:
                            page.close()
                finally:
                    context.close()
        finally:
            browser.close()
    return total


def main():
    with real_flask() as (app, identities, origin):
        backend = check_back_end(app,identities)
        browser = check_browsers(app,identities,origin)
        # 01-B: mock all account mutations in Chromium; fixture SQLite only.
        from qa_account_apple import run_account_apple
        run_account_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                          flask_cookie(app, identities["usuario"]))
        # 02-A: eleven real Flask views, synthetic CSV/Excel/results/downloads.
        from qa_tool_apple import run_tool_apple
        run_tool_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                       flask_cookie(app, identities["usuario"]))
        # Binance: aceptación UX real con CSV sintético y PDF no fiscal.
        from qa_binance_incomplete_browser import run_binance_incomplete
        run_binance_incomplete(
            origin, app.config.get("SESSION_COOKIE_NAME", "session"),
            flask_cookie(app, identities["usuario"]),
        )
        from qa_binance_incomplete_browser import run_binance_internal_error_ui
        run_binance_internal_error_ui(
            origin, app.config.get("SESSION_COOKIE_NAME", "session"),
            flask_cookie(app, identities["usuario"]),
        )
        from qa_binance_incomplete_browser import run_binance_rate_limit_ui
        run_binance_rate_limit_ui(
            origin, app.config.get("SESSION_COOKIE_NAME", "session"),
            flask_cookie(app, identities["usuario"]),
        )
        from qa_fifo_results_browser import run_fifo_results_browser
        run_fifo_results_browser(
            origin, app.config.get("SESSION_COOKIE_NAME", "session"),
            flask_cookie(app, identities["usuario"]),
        )
        # 03-A: Modelo 721 Apple con estados y POST 422 exclusivamente sintéticos.
        from qa_modelo721_apple import run_modelo721_apple
        run_modelo721_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                            flask_cookie(app, identities["usuario"]))
        # 04-A: guía pública Bitvavo, SEO y UI Apple; sin cambios fiscales.
        from qa_bitvavo_guide_apple import run_bitvavo_guide_apple
        run_bitvavo_guide_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                                flask_cookie(app, identities["usuario"]))
        # 04-B1: guía pública Binance, esquema SEO y patrón Apple aprobado.
        from qa_binance_guide_apple import run_binance_guide_apple
        run_binance_guide_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                                flask_cookie(app, identities["usuario"]))
        # Tutorial de Binance: misma tarjeta editorial que /recursos.
        from qa_binance_video_card import run_binance_video_card
        run_binance_video_card(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                               flask_cookie(app, identities["usuario"]))
        from qa_kraken_guide_apple import run_kraken_guide_apple
        run_kraken_guide_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                               flask_cookie(app, identities["usuario"]))
        from qa_coinbase_guide_apple import run_coinbase_guide_apple
        run_coinbase_guide_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                                 flask_cookie(app, identities["usuario"]))
        from qa_bit2me_guide_apple import run_bit2me_guide_apple
        run_bit2me_guide_apple(origin, app.config.get("SESSION_COOKIE_NAME", "session"),
                               flask_cookie(app, identities["usuario"]))
        from qa_contacto_integration import check_contacto
        check_contacto(app,origin)
        from qa_usage_apple import run_usage_apple
        run_usage_apple(app, origin, restrict_network, flask_cookie)
    print(f"Flask real: {backend} HTTP/API checks PASS; {browser} browser checks PASS")


if __name__ == "__main__":
    main()


