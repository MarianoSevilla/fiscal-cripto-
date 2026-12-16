"""Real Flask + Chromium, 13 widths, synthetic ledger, no payment calls."""
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from playwright.sync_api import sync_playwright
from qa_home_redesign import WIDTHS


def run_usage_apple(app, origin, restrict_network, flask_cookie):
    from models import db, User, CreditWallet, CreditPurchase, CreditAnalysis, CreditLedgerEntry
    now = datetime(2026, 12, 15, 11)
    with app.app_context():
        u = User(email="usage-browser@example.invalid", is_active=True, full_name="Usage synthetic", role="admin")
        db.session.add(u); db.session.flush()
        uid = u.id
        db.session.add(CreditWallet(user_id=uid, available_credits=310))
        purchase = CreditPurchase(id=str(uuid4()),user_id=uid,package_key="advanced",
                                  credits=460,amount_cents=4990,currency="eur",status="paid",
                                  idempotency_key=str(uuid4()),paid_at=now,created_at=now)
        db.session.add(purchase);db.session.flush()
        db.session.add(CreditLedgerEntry(user_id=uid,entry_type="purchase",available_delta=460,
                        reserved_delta=0,reference_id=purchase.id,idempotency_key=str(uuid4()),created_at=now))
        for exchange,amount in (("binance",100),("bitvavo",50)):
            now += timedelta(minutes=5)
            a=CreditAnalysis(id=str(uuid4()), user_id=uid,exchange=exchange,fiscal_years="2025",
                csv_rows=1,file_count=1,file_fingerprint="a"*64,idempotency_key=str(uuid4()),
                reserved_credits=amount,charged_credits=amount,status="consumed",result_type="definitive",
                created_at=now,correction_expires_at=now)
            db.session.add(a);db.session.flush()
            db.session.add(CreditLedgerEntry(user_id=uid,entry_type="reserve",available_delta=-amount,
                reserved_delta=amount,reference_id=a.id,idempotency_key=str(uuid4()),created_at=now))
            now += timedelta(minutes=1)
            db.session.add(CreditLedgerEntry(user_id=uid,entry_type="settle",available_delta=0,
                reserved_delta=-amount,reference_id=a.id,idempotency_key=str(uuid4()),created_at=now))
        db.session.commit()
    artifact=Path("qa-artifacts")
    artifact.mkdir(exist_ok=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        for width in WIDTHS:
            ctx=browser.new_context(viewport={"width":width,"height":900})
            ctx.route("**/*",restrict_network)
            ctx.add_cookies([{"name":app.config.get("SESSION_COOKIE_NAME","session"),
                             "value":flask_cookie(app,uid),"url":origin}])
            page=ctx.new_page()
            def geometry():
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
                assert page.locator("#site-nav").is_visible()
                assert page.locator(".apple-footer").is_visible()
                for selector in (".usage-kpi", ".usage-table td", ".usage-breakdown-row"):
                    for element in page.locator(selector+':visible').all():
                        bound=element.bounding_box()
                        assert bound and bound["x"]>=-1 and bound["x"]+bound["width"]<=width+1,(width,selector,bound)
                        assert element.evaluate("e=>e.scrollWidth <= e.clientWidth+1"),(width,selector)
            try:
                assert page.goto(origin+"/uso",wait_until="domcontentloaded").status==200
                assert page.locator("#available").text_content()=="310"
                assert not page.locator("#purchaseHistory").is_visible()
                assert not page.locator("#usageHistory").is_visible()
                geometry()
                page.locator("#snavSkeleton.snav-hidden").wait_for(state="attached")
                if width<=1200:
                    page.locator("#snavMenuToggle").click()
                    assert page.locator('#snavMobileMenu a[href="/uso"]').is_visible()
                    page.locator("#snavMenuToggle").click()
                else:
                    page.locator("#snavAvatar").click()
                    assert page.locator('#snavDropdown a[href="/uso"]').is_visible()
                    page.locator("#snavAvatar").click()
                if width in (390,768,1440):
                    page.screenshot(path=str(artifact/f"home_uso_{width}.png"),full_page=True)
                page.locator("#purchasedCard").click()
                assert page.locator("#purchaseHistory").is_visible()
                assert page.locator("#purchaseHistory tbody tr").count()==1
                geometry()
                page.locator("#usedCard").click()
                assert page.locator("#usageHistory").is_visible()
                assert not page.locator("#purchaseHistory").is_visible()
                assert page.locator("#usageHistory tbody tr").count()==2
                geometry()
                if width in (390,768,1440):
                    page.screenshot(path=str(artifact/f"home_uso_history_{width}.png"),full_page=True)
                page.locator("#usedCard").click()
                assert not page.locator("#usageHistory").is_visible()
                # Canonical hero equivalence against the approved public page.
                reference=ctx.new_page()
                reference.goto(origin+"/como-funciona",wait_until="domcontentloaded")
                for selector, props in [
                    (".how-intro",["backgroundColor","paddingTop","paddingBottom"]),
                    (".how-intro h1",["fontFamily","fontSize","fontWeight","lineHeight","marginBottom","maxWidth"]),
                    (".how-intro .how-lead",["color","fontSize","lineHeight","maxWidth"]),
                    ("#site-nav",["backgroundColor","minHeight","position"]),
                ]:
                    calc="(e,props)=>Object.fromEntries(props.map(p=>[p,getComputedStyle(e)[p]]))"
                    assert page.locator(selector).evaluate(calc,props)==reference.locator(selector).evaluate(calc,props),(width,selector)
                reference.close()
                page.locator(".usage-purchase-action").click()
                page.wait_for_url(origin + "/uso?buy=1", wait_until="domcontentloaded")
                page.get_by_role("heading",name="Comprar créditos",exact=True).wait_for(state="visible")
                assert page.locator("button[data-package]:disabled").count()==3
                geometry()
            finally:
                ctx.close()
        browser.close()
    print("USAGE_APPLE_QA: PASS (13 widths, private navigation, summary, both histories, closed sales and canonical hero)")
