"""Private credit usage reads, synthetic SQLite only."""
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from flask import Flask
from flask_login import LoginManager
from models import db, User, CreditWallet, CreditLedgerEntry, CreditPurchase, CreditAnalysis
from credit_usage import credit_usage
from credits_routes import credits_bp


@pytest.fixture
def usage_app(tmp_path):
    root = Path(__file__).resolve().parents[1]
    app = Flask("usage-test", template_folder=str(root / "templates"))
    app.config.update(TESTING=True, SECRET_KEY="synthetic-usage-secret",
                      SQLALCHEMY_DATABASE_URI="sqlite:///" + str(tmp_path / "usage.sqlite"),
                      CREDITS_ENABLED=False, CREDITS_LIVE_ENABLED=False)
    db.init_app(app)
    login = LoginManager(app)

    @login.user_loader
    def load_user(id):
        return db.session.get(User, int(id))

    app.register_blueprint(credits_bp)
    with app.app_context():
        db.create_all()
        users = [User(email=f"usage-{i}@example.invalid", is_active=True, role="admin") for i in range(3)]
        db.session.add_all(users)
        db.session.flush()
        ids = [u.id for u in users]
        db.session.commit()
    yield app, ids
    with app.app_context():
        db.session.remove()
        db.drop_all()


def seed(owner, other):
    stamp = datetime(2026, 12, 3, 10)
    db.session.add_all([
        CreditWallet(user_id=owner, available_credits=260, reserved_credits=50),
        CreditWallet(user_id=other, available_credits=110),
    ])
    def entry(user, kind, av, res, ref):
        nonlocal stamp
        stamp += timedelta(days=1)
        db.session.add(CreditLedgerEntry(user_id=user, entry_type=kind,
            available_delta=av, reserved_delta=res, reference_id=ref,
            idempotency_key=str(uuid4()), created_at=stamp))
        db.session.flush()
    def buy(user, amount, cents, status="paid"):
        id = str(uuid4())
        db.session.add(CreditPurchase(id=id, user_id=user, package_key="standard",
            credits=amount, amount_cents=cents, status=status,
            idempotency_key=str(uuid4()), created_at=stamp, paid_at=stamp if status=="paid" else None))
        db.session.flush()
        if status=="paid":
            entry(user,"purchase",amount,0,id)
    def analysis(exchange, amount, result, state):
        id = str(uuid4())
        db.session.add(CreditAnalysis(id=id,user_id=owner,exchange=exchange,fiscal_years="2025",
            csv_rows=1,file_count=1,file_fingerprint="a"*64,idempotency_key=str(uuid4()),
            reserved_credits=amount,charged_credits=amount if state=="consumed" else 0,
            status=state,result_type=result,created_at=stamp,correction_expires_at=stamp))
        db.session.flush()
        entry(owner,"reserve",-amount,amount,id)
        if state=="consumed":
            entry(owner,"settle",0,-amount,id)
        return id
    buy(owner,230,2990)
    refunded=analysis("bitvavo",50,"definitive","consumed")
    buy(other,110,1590)
    buy(owner,230,2990)
    analysis("binance",100,"provisional","consumed")
    refunded_row=db.session.get(CreditAnalysis,refunded)
    refunded_row.status="released"
    entry(owner,"support_reimburse",50,0,refunded)
    analysis("bitget",100,None,"reserved")
    buy(owner,460,4990,"pending")  # no ledger entry, never counted
    # 460 - 100 net used - 100 reserved = 260 available.
    wallet=db.session.get(CreditWallet,owner);wallet.reserved_credits=100
    db.session.commit()


def _login(client, id):
    with client.session_transaction() as session:
        session["_user_id"] = str(id)
        session["_fresh"] = True


def test_usage_snapshot_and_owner_isolation(usage_app):
    app,(owner,other,empty)=usage_app
    with app.app_context():
        seed(owner,other)
        data=credit_usage(owner)
        assert [data[k] for k in ("bought","used","available","reserved")] == [460,100,260,100]
        assert [x["available"] for x in data["purchases"]] == [410,230]
        assert [x["amount"] for x in data["usages"]] == [-50,100,50]
        assert [x["available"] for x in data["usages"]] == [360,310,180]
        assert data["exchanges"] == [{"name":"Binance","amount":100,"width":100.0}]
        assert credit_usage(other)["bought"] == 110
        assert credit_usage(empty)["available"] == 0
        assert not credit_usage(owner,purchase_page=2)["purchases"]
        assert sum(data[k] for k in ("used_pct","reserved_pct","available_pct")) == 100
    client=app.test_client()
    assert client.get("/uso").status_code == 401
    _login(client,owner)
    response=client.get("/uso?detail=purchase&user_id="+str(other))
    assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
    body=response.get_data(as_text=True)
    assert 'id="purchased">460</strong>' in body
    assert 'id="available">260</strong>' in body
    assert "29,90 €" in body and "15,90 €" not in body
    response=client.get("/uso?buy=1")
    assert b'data-package="basic" disabled' in response.data
    _login(client,other)
    assert 'id="purchased">110</strong>' in client.get("/uso").get_data(as_text=True)


def test_usage_fails_closed_on_wallet_mismatch(usage_app):
    app,(owner,other,_)=usage_app
    with app.app_context():
        seed(owner,other)
        db.session.get(CreditWallet,owner).available_credits += 1
        db.session.commit()
        with pytest.raises(ValueError,match="Unreconciled"):
            credit_usage(owner)
    client=app.test_client();_login(client,owner)
    body=client.get("/uso").get_data(as_text=True)
    assert "No podemos consultar tus créditos" in body
    assert 'id="available"' not in body

@pytest.mark.parametrize("role", ["user", "fiscal_advisor"])
def test_usage_denies_non_admin_even_with_existing_own_credits(usage_app, role):
    app, (owner, other, _) = usage_app
    with app.app_context():
        seed(owner, other)
        db.session.get(User, owner).role = role
        db.session.commit()
    client = app.test_client()
    _login(client, owner)
    for path in ("/uso", "/uso?buy=1", "/uso?detail=purchase", "/uso?detail=usage"):
        response = client.get(path)
        assert response.status_code == 404
        assert b'id="available"' not in response.data
