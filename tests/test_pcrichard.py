"""P.C. Richard & Son support tests.

Fixture/API level only: selectors in app/pcrichard_selectors.py are
NOT live-verified yet. These tests prove site routing, API
validation, DB migration, and the worker walk on local fixture
pages built from best-effort label wording. They do NOT prove a
live pcrichard.com checkout or place-order.
"""
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.main import create_app
from app.pcrichard_selectors import (fulfillment_available,
                                     parse_model)
from app.state_machine import TaskState
from app.worker import CheckoutWorker, task_site

SITE = Path(__file__).parent / "fixtures" / "site"
CARD = "4111111111111111"  # test card, fixture only
MODEL = "TESTMODEL1"

GUEST = {
    "email": "guest@example.com", "first_name": "Guest",
    "last_name": "Buyer", "phone": "5551234567",
    "address_line1": "123 Main Street", "city": "Buffalo",
    "state": "NY", "zip": "14201",
    "card_number": CARD, "card_expiry": "12/30", "card_cvv": "123",
}


def make_client(tmp_path):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    return TestClient(create_app(settings))


def make_worker(db, tmp_path, box):
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", headless=True,
                        queue_timeout_seconds=10)
    return CheckoutWorker(db, settings=settings, box=box)


# -- API routing / validation -----------------------------------------

def test_site_defaults_to_bestbuy(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest", "guest": GUEST,
        "start": False})
    assert res.status_code == 200
    assert res.json()["site"] == "bestbuy"
    status = client.get(res.json()["status_url"])
    assert status.json()["task"]["site"] == "bestbuy"


def test_pcrichard_model_and_url_accepted(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "HADSKABAH",
        "checkout_mode": "guest", "guest": GUEST,
        "fulfillment": "pickup", "pickup_zip": "10001",
        "start": False})
    assert res.status_code == 200
    assert res.json()["site"] == "pcrichard"
    status = client.get(res.json()["status_url"])
    assert status.json()["task"]["site"] == "pcrichard"
    assert CARD not in status.text
    res = client.post("/api/checkout", json={
        "site": "pcrichard",
        "product_url": "https://www.pcrichard.com/fixture-tv/"
                       "HADSKABAH.html",
        "checkout_mode": "guest", "guest": GUEST, "start": False})
    assert res.status_code == 200
    assert res.json()["dry_run"] is True


def test_pcrichard_validation_rejects_mismatch_and_paypal(tmp_path):
    client = make_client(tmp_path)
    # Best Buy link with P.C. Richard site (and the reverse).
    res = client.post("/api/checkout", json={
        "site": "pcrichard",
        "product_url": "https://www.bestbuy.com/site/x/1234567.p",
        "checkout_mode": "guest", "guest": GUEST, "start": False})
    assert res.status_code == 400
    assert "pcrichard.com" in res.json()["detail"]
    res = client.post("/api/checkout", json={
        "product_url": "https://www.pcrichard.com/x/HADSKABAH.html",
        "checkout_mode": "guest", "guest": GUEST, "start": False})
    assert res.status_code == 400
    assert "bestbuy.com" in res.json()["detail"]
    # PayPal is not a P.C. Richard payment method here.
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "HADSKABAH",
        "checkout_mode": "guest", "guest": GUEST,
        "payment_method": "paypal", "start": False})
    assert res.status_code == 400
    assert "PayPal" in res.json()["detail"]
    # Bad model characters / unknown site.
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "not a model!",
        "checkout_mode": "guest", "guest": GUEST, "start": False})
    assert res.status_code == 400
    res = client.post("/api/checkout", json={
        "site": "walmart", "sku": "1234567",
        "checkout_mode": "guest", "guest": GUEST, "start": False})
    assert res.status_code == 422
    # Live still needs max_price on P.C. Richard too.
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "HADSKABAH",
        "checkout_mode": "guest", "guest": GUEST,
        "dry_run": False, "start": False})
    assert res.status_code == 400
    assert "max_price" in res.json()["detail"]


def test_account_site_mismatch_rejected(tmp_path):
    client = make_client(tmp_path)
    account_id = client.post("/api/accounts", json={
        "email": "buyer@example.com", "password": "secret-pass",
    }).json()["id"]
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "HADSKABAH",
        "checkout_mode": "account", "account_id": account_id,
        "start": False})
    assert res.status_code == 400
    assert "bestbuy" in res.json()["detail"]
    # Same account added under P.C. Richard is accepted.
    pc_account_id = client.post("/api/accounts", json={
        "email": "buyer2@example.com", "password": "secret-pass",
        "site": "pcrichard"}).json()["id"]
    res = client.post("/api/checkout", json={
        "site": "pcrichard", "sku": "HADSKABAH",
        "checkout_mode": "account", "account_id": pc_account_id,
        "start": False})
    assert res.status_code == 200


def test_product_and_task_site_routing(tmp_path):
    client = make_client(tmp_path)
    product_id = client.post("/api/products", json={
        "site": "pcrichard",
        "url": "https://www.pcrichard.com/x/HADSKABAH.html",
        "sku": "HADSKABAH", "max_price": 500}).json()["id"]
    products = client.get("/api/products").json()
    assert products[0]["site"] == "pcrichard"
    account_id = client.post("/api/accounts", json={
        "email": "buyer@example.com", "site": "pcrichard",
    }).json()["id"]
    # Task inherits the product site.
    res = client.post("/api/tasks", json={
        "product_id": product_id, "account_id": account_id,
        "dry_run": True})
    assert res.status_code == 200
    assert res.json()["site"] == "pcrichard"
    # Explicit mismatched site is rejected.
    res = client.post("/api/tasks", json={
        "site": "bestbuy", "product_id": product_id,
        "account_id": account_id, "dry_run": True})
    assert res.status_code == 400


# -- DB migration -------------------------------------------------------

def test_migration_existing_db_without_site_column(tmp_path):
    """Old DB: tables exist, no site column, rows present. Opening
    it must add the column and default old rows to bestbuy."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE accounts (
            id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE,
            password_enc TEXT, storage_state_enc TEXT,
            session_status TEXT NOT NULL DEFAULT 'unknown',
            group_name TEXT NOT NULL DEFAULT 'default',
            status TEXT NOT NULL DEFAULT 'active',
            last_login_at TEXT, created_at TEXT NOT NULL);
        CREATE TABLE products (
            id INTEGER PRIMARY KEY, url TEXT NOT NULL, sku TEXT,
            title TEXT, max_price REAL,
            quantity INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY,
            product_id INTEGER NOT NULL REFERENCES products(id),
            account_id INTEGER REFERENCES accounts(id),
            proxy_id INTEGER, state TEXT NOT NULL DEFAULT 'CREATED',
            priority INTEGER NOT NULL DEFAULT 0,
            dry_run INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, started_at TEXT,
            finished_at TEXT);
        INSERT INTO accounts(email, created_at)
            VALUES ('old@example.com', '2026-12-24');
        INSERT INTO products(url, sku) VALUES
            ('https://www.bestbuy.com/site/x/1234567.p', '1234567');
        INSERT INTO tasks(product_id, account_id, created_at)
            VALUES (1, 1, '2026-12-24');
    """)
    conn.commit()
    conn.close()

    db = Database(path)
    for table in ("tasks", "products", "accounts"):
        cols = {r["name"] for r in
                db.conn.execute(f"PRAGMA table_info({table})")}
        assert "site" in cols, table
    assert db.get_task(1)["site"] == "bestbuy"
    assert db.list_products()[0]["site"] == "bestbuy"
    assert db.list_accounts()[0]["site"] == "bestbuy"
    # New P.C. Richard rows work on the migrated DB.
    product_id = db.add_product(
        "https://www.pcrichard.com/x/HADSKABAH.html", "HADSKABAH",
        None, 500.0, site="pcrichard")
    task_id = db.create_task(product_id, None, dry_run=True,
                             checkout_mode="guest", site="pcrichard")
    assert db.get_task(task_id)["site"] == "pcrichard"
    db.close()
    # Reopening is idempotent.
    db = Database(path)
    assert db.get_task(1)["site"] == "bestbuy"
    db.close()


# -- selector helpers ---------------------------------------------------

def test_pcrichard_selector_helpers():
    assert task_site({}) == "bestbuy"
    assert task_site({"site": "pcrichard"}) == "pcrichard"
    assert parse_model("Model: HADSKABAH") == "HADSKABAH"
    assert parse_model(
        "", "https://www.pcrichard.com/nintendo-switch/"
            "HADSKABAH.html") == "HADSKABAH"
    page = "In-Store Pickup\nHome Delivery\nAdd to Cart"
    assert fulfillment_available(page, "pickup")
    assert fulfillment_available(page, "delivery")
    assert not fulfillment_available(
        "In-Store Pickup unavailable\nHome Delivery", "pickup")


# -- fixture worker walks ----------------------------------------------

def _guest_task(db, box, fixture, dry_run, fulfillment,
                max_price=100.0):
    product_id = db.add_product(
        (SITE / fixture).as_uri(), MODEL, "Fixture TV",
        max_price, quantity=1, site="pcrichard")
    return db.create_task(
        product_id, None, dry_run=dry_run, checkout_mode="guest",
        fulfillment=fulfillment, pickup_zip="14201",
        guest_details_enc=box.encrypt(json.dumps(GUEST)),
        site="pcrichard")


def test_pcrichard_guest_dry_run_pickup_fixture(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    task_id = _guest_task(db, box, "pcrichard-product.html",
                          dry_run=True, fulfillment="pickup")
    final = asyncio.run(make_worker(db, tmp_path, box).run(task_id))
    assert final is TaskState.CANCELLED
    events = [e["message"] for e in db.list_events(task_id)]
    assert any("mini-cart: went to cart" in m for m in events)
    assert any("cart fulfillment selected: pickup" in m
               for m in events)
    assert any("pickup store: page default" in m for m in events)
    assert any("guest checkout entered" in m for m in events)
    assert any("walked to payment" in m for m in events)
    assert any("card not entered" in m for m in events)
    assert db.stats()["orders"] == 0
    assert all(CARD not in m for m in events)
    db.close()


def test_pcrichard_guest_live_delivery_and_guard(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    task_id = _guest_task(db, box, "pcrichard-product.html",
                          dry_run=False, fulfillment="delivery")
    final = asyncio.run(make_worker(db, tmp_path, box).run(task_id))
    assert final is TaskState.SUCCESS
    orders = db.conn.execute("SELECT * FROM orders").fetchall()
    assert len(orders) == 1
    assert orders[0]["order_number"] == "PCR-FIXTURE-001"
    db.close()

    # Max-price guard: $49.99 total over $10 max -> no order.
    db = Database(tmp_path / "bot2.db")
    task_id = _guest_task(db, box, "pcrichard-product.html",
                          dry_run=False, fulfillment="delivery",
                          max_price=10.0)
    settings = Settings(db_path=tmp_path / "bot2.db",
                        log_dir=tmp_path / "logs", headless=True,
                        queue_timeout_seconds=10)
    final = asyncio.run(
        CheckoutWorker(db, settings=settings, box=box).run(task_id))
    assert final is TaskState.FAILED
    assert db.stats()["orders"] == 0
    db.close()


def test_pcrichard_model_search_fixture(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    task_id = _guest_task(db, box, "pcrichard-search.html",
                          dry_run=True, fulfillment="delivery")
    final = asyncio.run(make_worker(db, tmp_path, box).run(task_id))
    assert final is TaskState.CANCELLED
    events = [e["message"] for e in db.list_events(task_id)]
    assert any("search result opened" in m for m in events)
    assert db.stats()["orders"] == 0
    db.close()


def test_pcrichard_account_saved_card_fixture(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    account_id = db.add_account(
        "buyer@example.com", box.encrypt("fixture-password"),
        site="pcrichard")
    db.update_account(account_id, card_cvv_enc=box.encrypt("123"))
    product_id = db.add_product(
        (SITE / "pcrichard-product.html").as_uri(), MODEL,
        "Fixture TV", 100.0, quantity=1, site="pcrichard")
    task_id = db.create_task(
        product_id, account_id, dry_run=False,
        checkout_mode="account", fulfillment="pickup",
        pickup_zip="14201", site="pcrichard")
    final = asyncio.run(make_worker(db, tmp_path, box).run(task_id))
    assert final is TaskState.SUCCESS
    events = [e["message"] for e in db.list_events(task_id)]
    assert any("sign-in submitted" in m for m in events)
    assert any("CVV filled from dashboard" in m for m in events)
    assert all("fixture-password" not in m for m in events)
    orders = db.conn.execute("SELECT * FROM orders").fetchall()
    assert orders[0]["order_number"] == "PCR-FIXTURE-001"
    db.close()


def test_pcrichard_block_page_parks_manual(tmp_path):
    """403 'Web Page Blocked' -> NEEDS_MANUAL, no retry loop."""
    from app.browser_session import BrowserSession
    from app.worker import NeedsManual
    import pytest
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    worker = make_worker(db, tmp_path, box)
    product_id = db.add_product(
        (SITE / "pcrichard-blocked.html").as_uri(), MODEL,
        "Fixture", 100.0, site="pcrichard")
    task_id = db.create_task(product_id, None, dry_run=True,
                             checkout_mode="guest",
                             site="pcrichard")
    task = db.get_task(task_id, internal=True)
    product = worker._product(task)

    async def go():
        worker.session = BrowserSession(headless=True)
        await worker.session.start()
        try:
            with pytest.raises(NeedsManual, match="block page"):
                await worker._pc_goto_product(task, product)
        finally:
            await worker.session.close()
    asyncio.run(go())
    db.close()


def test_pcrichard_address_verification_parks_manual(tmp_path):
    """Unverifiable address (only EDIT ADDRESS) -> NEEDS_MANUAL,
    never silently change the buyer address."""
    from app.browser_session import BrowserSession
    from app.worker import NeedsManual
    import pytest
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    worker = make_worker(db, tmp_path, box)
    product_id = db.add_product(
        (SITE / "pcrichard-product.html").as_uri(), MODEL,
        "Fixture", 100.0, site="pcrichard")
    task_id = db.create_task(product_id, None, dry_run=True,
                             checkout_mode="guest",
                             fulfillment="delivery",
                             site="pcrichard")
    task = db.get_task(task_id, internal=True)

    async def go():
        worker.session = BrowserSession(headless=True)
        await worker.session.start()
        try:
            await worker.session.goto(
                (SITE / "pcrichard-address-verify.html").as_uri())
            with pytest.raises(NeedsManual, match="could not verify"):
                await worker._pc_delivery_address(task, dict(GUEST))
        finally:
            await worker.session.close()
    asyncio.run(go())
    db.close()
