"""Cross-family Apple hero contract: use the owner's canonical Cómo funciona.
Unlike comparing one exchange guide with another, this detects shared drift.
All traffic stays on the isolated local server; no real accounts or payments.
"""
from pathlib import Path
from qa_home_redesign import WIDTHS, context
from qa_advisory_apple import styles
from qa_apple_panel_standard import assert_home_panels

GUIDES=("binance","bit2me","bitvavo","coinbase","kraken","nexo","cryptocom")
REF="/como-funciona"
ART=Path("qa-artifacts")

def compare(page,sel,ref,ref_sel,props,width,name):
    actual=styles(page,sel,props)
    expected=styles(ref,ref_sel,props)
    assert actual==expected,(name,width,sel,actual,expected)

def full_width(page,selector,container):
    a=page.locator(selector).bounding_box()
    b=page.locator(container).bounding_box()
    pads=page.locator(container).evaluate("e=>[parseFloat(getComputedStyle(e).paddingLeft),parseFloat(getComputedStyle(e).paddingRight)]")
    assert abs(a["x"]-b["x"]-pads[0])<1,(selector,a,b,pads)
    assert abs(a["width"]-(b["width"]-sum(pads)))<1,(selector,a,b,pads)


def mid_cta(page):
    card=page.locator(".content-main.prose > .cta-mid")
    assert card.count()==1
    return card

def cta_bottom_gap(page):
    card=mid_cta(page)
    a=card.bounding_box()
    b=card.locator(".cta-buttons").bounding_box()
    return a["y"]+a["height"]-b["y"]-b["height"]

def compare_mid_cta(page,reference,width,name):
    card=mid_cta(page)
    selector=".content-main.prose > .cta-mid"
    if name == "nexo":
        first = page.locator(".content-main.prose > .asistencia-block:not(.cta-mid)")
        cards = page.locator("main .asistencia-block")
        assert cards.count() == 3
        for panel in cards.all():
            assert panel.evaluate("e=>e.innerHTML.trim()") == first.evaluate("e=>e.innerHTML.trim()")
            assert panel.locator("a").count() == 1
            assert panel.locator("a").inner_text().strip() == "Generar informe fiscal"
            assert panel.locator("a").get_attribute("href") == "/nexo"
            assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        assert page.locator(".cta-final .cta-micro").count() == 0
        headers = page.locator("th.nexo-nowrap")
        assert headers.count() == 2
        for header in headers.all():
            assert header.evaluate("e=>{const r=document.createRange();r.selectNodeContents(e);return r.getClientRects().length===1 && r.getBoundingClientRect().width<=e.clientWidth}")
        return
    assert card.evaluate("e=>Array.from(e.children,c=>c.tagName+':'+c.className).join('|')")==mid_cta(reference).evaluate("e=>Array.from(e.children,c=>c.tagName+':'+c.className).join('|')"),(name,width,"CTA structure")
    assert card.locator(".cta-micro-text").count()==0
    assert page.locator(".sidebar-note").count()==0
    first=".content-main.prose > .asistencia-block:not(.cta-mid)"
    assert page.locator(first).count()==1
    standard_badge=page.locator(first+" .asistencia-badge").inner_text().strip()
    for target in (selector,".cta-final .cta-mid"):
        assert page.locator(target+" .asistencia-badge").inner_text().strip()==standard_badge,(name,width,target,"green label")
        compare(page,target,page,first,["background-color","border-radius","border-top-width","border-top-color","padding-top","padding-right","padding-bottom","padding-left"],width,name)
        compare(page,target+" .asistencia-badge",page,first+" .asistencia-badge",["font-family","font-size","font-weight","line-height","color","margin-bottom","padding-top"],width,name)
        compare(page,target+" p strong",page,first+" p strong",["font-size","font-weight","line-height","color","margin-bottom"],width,name)
        compare(page,target+" .cta-benefits",page,first+" .asistencia-bullets",["gap","margin-top","margin-bottom","padding-left"],width,name)
        compare(page,target+" .cta-benefits > li:first-child",page,first+" .asistencia-bullets > li:first-child",["font-size","color","letter-spacing"],width,name)
        assert page.locator(target).evaluate("e=>e.scrollWidth<=e.clientWidth+1"),(name,width,target,"overflow")
    assert card.locator(".cta-benefits > li").count()==3
    assert card.locator(".cta-buttons > a").count()==2
    assert card.locator(".btn-cta").get_attribute("href")=="/"+name
    exchange_names={"binance":"Binance","bitvavo":"Bitvavo","kraken":"Kraken","coinbase":"Coinbase","nexo":"Nexo","cryptocom":"Crypto.com","bit2me":"Bit2Me"}
    expected_label="Subir CSV de "+exchange_names[name]
    assert card.locator(".btn-cta").inner_text().strip()==expected_label,(name,width,"mid CTA label")
    final=page.locator('.cta-final .btn-cta')
    assert final.count()==1 and final.inner_text().strip()==expected_label,(name,width,"final CTA label")
    assert final.get_attribute("href")=="/"+name
    assert card.locator(".btn-outline").get_attribute("href")=="/asesoramiento-fiscal-criptomonedas"
    pairs=[
        ("",["background-color","border-radius","border-top-width","border-top-color","padding-top","padding-right","padding-bottom","padding-left","margin-top","margin-bottom","text-align"]),
        (" p strong",["font-family","font-size","font-weight","line-height","letter-spacing","color","margin-bottom"]),
        (" .asistencia-badge",["font-family","font-size","font-weight","color","margin-bottom"]),
        (" > p",["font-family","font-size","line-height","color","margin-bottom"]),
        (" .cta-benefits",["display","flex-direction","gap","margin-top","margin-bottom","padding-left"]),
        (" .cta-benefits > li:first-child",["font-family","font-size","line-height","color","gap"]),
        (" .cta-buttons",["display","flex-direction","flex-wrap","gap","justify-content"]),
        (" .btn-cta",["font-family","font-size","font-weight","line-height","border-radius","min-height","padding-top","padding-bottom","padding-left","padding-right","background-color","color"]),
        (" .btn-outline",["font-family","font-size","font-weight","line-height","border-radius","min-height","padding-top","padding-bottom","padding-left","padding-right","background-color","color"]),
    ]
    for suffix,props in pairs:
        compare(page,selector+suffix,reference,selector+suffix,props,width,name)
    gap=cta_bottom_gap(page)
    expected=cta_bottom_gap(reference)
    assert abs(gap-expected)<1,(name,width,"space below buttons",gap,expected)
    assert abs(card.bounding_box()["width"]-mid_cta(reference).bounding_box()["width"])<1,(name,width,"card width")
    assert card.evaluate("e=>e.scrollWidth<=e.clientWidth+1"),(name,width,"CTA overflow")
    # Content-specific button labels and wrapping may change the card height.
    # The shared layout, bottom spacing and control styles must not change.
    if width in (390,768,1440):
        card.screenshot(path=str(ART/f"home_apple_mid_cta_{name}_{width}.png"),animations="disabled")
        page.locator(".cta-final .cta-mid").screenshot(path=str(ART/f"home_apple_final_cta_{name}_{width}.png"),animations="disabled")
        page.locator(first).screenshot(path=str(ART/f"home_apple_first_cta_{name}_{width}.png"),animations="disabled")


def run_apple_hero_standard(browser,origin):
    ART.mkdir(exist_ok=True)
    for width in WIDTHS:
        ctx,violations=context(browser,width=width,height=900)
        ref=ctx.new_page()
        assert ref.goto(origin+REF,wait_until="networkidle").status==200
        home=ctx.new_page()
        assert home.goto(origin+"/",wait_until="networkidle").status==200
        cta_reference=ctx.new_page()
        assert cta_reference.goto(origin+"/static/exchanges/bitvavo.html",wait_until="networkidle").status==200
        for name in GUIDES:
            page=ctx.new_page()
            errors=[]
            page.on("pageerror",lambda e:errors.append(str(e)))
            assert page.goto(origin+"/static/exchanges/"+name+".html",wait_until="networkidle").status==200
            assert page.locator("#snavBtnSignup").text_content()==ref.locator("#snavBtnSignup").text_content()=="Crear cuenta",(name,width,"signup label")
            compare(page,"#site-nav",ref,"#site-nav",["background-color","min-height","position"],width,name)
            if width>1200:
                compare(page,"#snavBtnSignup",ref,"#snavBtnSignup",["background-color","color","font-family","font-size","font-weight","padding-left","padding-right","border-radius","width","height"],width,name)
            compare(page,".hero",ref,".how-intro",["padding-top","padding-bottom","background-color","color"],width,name)
            compare(page,".hero .wrap",ref,".how-intro .apple-container",["width","max-width","padding-left","padding-right"],width,name)
            compare(page,".hero h1",ref,".how-intro h1",["font-family","font-size","font-weight","line-height","letter-spacing","max-width","width","margin-bottom","text-wrap"],width,name)
            compare(page,".hero-desc",ref,".how-lead",["font-family","font-size","line-height","color","max-width","width","margin-bottom"],width,name)
            compare(page,".hero-badge",ref,".how-intro .apple-eyebrow",["font-size","font-weight","color","letter-spacing","margin-bottom"],width,name)
            for selector in (".hero h1",".hero-desc"):
                full_width(page,selector,".hero .wrap")
            hero=page.locator(".hero").bounding_box()
            desc=page.locator(".hero-desc").bounding_box()
            nav=page.locator("#site-nav").bounding_box()
            gap=hero["y"]+hero["height"]-desc["y"]-desc["height"]
            expected=float(styles(ref,".how-intro",["padding-bottom"])["padding-bottom"].removesuffix("px"))
            assert abs(gap-expected)<1,(name,width,gap,expected)
            assert abs(hero["y"]-nav["y"]-nav["height"])<1,(name,width,hero,nav)
            assert page.locator(".hero h1 br").count()==0,(name,width,"forced break")
            assert page.locator(".hero .hero-snippet").count()==0,(name,width,"editorial card inside intro")
            # The approved family order is hero, initial CTA, editorial article.
            content=page.locator(".content-main.prose")
            assert content.count()==1,(name,width,"main article count")
            assert content.evaluate("""e=>{
                const first=e.firstElementChild;
                return first?.matches("div.asistencia-block:not(.cta-mid)") &&
                    first.nextElementSibling?.matches("h2:not(.asistencia-badge)");
            }"""),(name,width,"the initial CTA must precede all editorial content")
            first_card=content.locator(":scope > .asistencia-block:not(.cta-mid)")
            assert first_card.count()==1 and first_card.is_visible()
            assert first_card.locator(".btn-asistencia").get_attribute("href")=="/"+name
            if name=="coinbase":
                snippet=page.locator(".content-main #definicion")
                assert snippet.count()==1 and snippet.is_visible(),(name,width,"editorial definition missing")
                assert snippet.bounding_box()["y"]>=hero["y"]+hero["height"]-1,(name,width,"definition overlaps intro")
                assert snippet.evaluate("""e=>e.matches("p#definicion:not([class])") &&
                    e.previousElementSibling?.matches("h2#fifo")"""),(name,width,"definition must be plain prose in the FIFO section")
                card_rect=first_card.bounding_box()
                assert snippet.bounding_box()["y"]>=card_rect["y"]+card_rect["height"]-1,(name,width,"definition precedes CTA")
                props=["font-family","font-size","line-height","color","background-color","padding-top","padding-bottom","border-left-width"]
                compare(page,"#definicion",page,"#fifo + p + p",props,width,name)
                assert "accounts.coinbase.com/statements" in snippet.inner_text()
                assert "1626" in snippet.inner_text() and "0033" in snippet.inner_text()
            assert page.locator(".hero").evaluate("e=>e.scrollWidth<=e.clientWidth+1"),(name,width,"hero overflow")
            compare_mid_cta(page,cta_reference,width,name)
            assert_home_panels(page,home,width,name,3)
            assert not errors and not violations,(name,width,errors,violations)
            if width in (390,768,1440):
                page.locator(".hero").screenshot(path=str(ART/f"home_apple_hero_{name}_{width}.png"),animations="disabled")
            page.close()
        ctx.close()
    print(f"APPLE_HERO_STANDARD: PASS ({len(GUIDES)} guides × {len(WIDTHS)} widths; canonical cross-family equality)")
