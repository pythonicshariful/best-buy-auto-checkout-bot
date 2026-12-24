"""Guest checkout + pickup/delivery + /api/checkout tests.

Fixture/API level only: this proves validation, selector-pattern
matching and the worker walk on local fixture pages. It does NOT
prove live bestbuy.com guest/pickup selectors.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.main import create_app
from app.selectors import (fulfillment_available,
                           guest_option_available)
from app.state_machine import TaskState
from app.worker import CheckoutWorker

SITE = Path(__file__).parent / "fixtures" / "site"
CARD = "4111111111111111"  # test card, fixture only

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


def test_guest_missing_card_rejected(tmp_path):
    client = make_client(tmp_path)
    guest = {k: v for k, v in GUEST.items() if k != "card_number"}
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest",
        "guest": guest, "start": False})
    assert res.status_code == 422
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest", "start": False})
    assert res.status_code == 400
    assert "guest" in res.json()["detail"]


def test_account_missing_account_id_rejected(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "account", "start": False})
    assert res.status_code == 400
    assert "account_id" in res.json()["detail"]
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "account",
        "account_id": 9999, "start": False})
    assert res.status_code == 400


def test_pickup_without_zip_or_store_handled(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest", "guest": GUEST,
        "fulfillment": "pickup", "start": False})
    assert res.status_code == 200
    body = res.json()
    assert body["fulfillment"] == "pickup"
    assert any("pickup_zip" in w for w in body["warnings"])


def test_dry_run_defaults_true_and_live_needs_max_price(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "product_url": "https://www.bestbuy.com/site/x/1234567.p",
        "checkout_mode": "guest", "guest": GUEST,
        "fulfillment": "delivery", "start": False})
    assert res.status_code == 200
    assert res.json()["dry_run"] is True
    # Live without a price guard is refused.
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest", "guest": GUEST,
        "dry_run": False, "start": False})
    assert res.status_code == 400
    assert "max_price" in res.json()["detail"]


def test_guest_card_never_returned_or_stored_plaintext(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/checkout", json={
        "sku": "1234567", "checkout_mode": "guest", "guest": GUEST,
        "fulfillment": "pickup", "pickup_zip": "14201",
        "start": False})
    assert res.status_code == 200
    assert CARD not in res.text
    status = client.get(res.json()["status_url"])
    assert status.status_code == 200
    assert CARD not in status.text and "123" != status.text
    assert status.json()["task"]["checkout_mode"] == "guest"
    assert status.json()["task"]["account_id"] is None
    # Raw DB bytes must not contain the card number either.
    assert CARD.encode() not in (tmp_path / "bot.db").read_bytes()


def test_fulfillment_and_guest_patterns_on_fixture_text():
    pickup_page = "Store pickup\nShipping\nAdd to Cart"
    assert fulfillment_available(pickup_page, "pickup")
    assert fulfillment_available(pickup_page, "delivery")
    assert not fulfillment_available(
        "Store pickup unavailable\nShipping", "pickup")
    assert fulfillment_available(
        "Store pickup unavailable\nShipping", "delivery")
    assert guest_option_available("Sign in\nContinue as guest")
    assert not guest_option_available("Sign in\nCreate account")
    for name in ("guest-product.html", "guest-form.html"):
        text = (SITE / name).read_text()
        assert fulfillment_available(text, "pickup")
    assert guest_option_available(
        (SITE / "guest-signin.html").read_text())
    # Live-captured radio names (2026-12-24, en-dash + dynamic tail)
    live = "Pickup \u2013 FREE Today\nShipping \u2013 FREE Sat, Dec 26"
    assert fulfillment_available(live, "pickup")
    assert fulfillment_available(live, "delivery")


def test_guest_dry_run_walk_on_fixture(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    product_id = db.add_product(
        (SITE / "guest-product.html").as_uri(), "1234567",
        "Fixture", 100.0, quantity=1)
    task_id = db.create_task(
        product_id, None, dry_run=True, checkout_mode="guest",
        fulfillment="pickup", pickup_zip="14201",
        guest_details_enc=box.encrypt(json.dumps(GUEST)))
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", headless=True,
                        queue_timeout_seconds=10)
    worker = CheckoutWorker(db, settings=settings, box=box)
    final = asyncio.run(worker.run(task_id))
    assert final is TaskState.CANCELLED
    events = [e["message"] for e in db.list_events(task_id)]
    assert any("guest checkout entered" in m for m in events)
    assert any("fulfillment selected: pickup" in m for m in events)
    assert any("card not entered" in m for m in events)
    assert db.stats()["orders"] == 0
    # Card number/CVV never appear in any event log.
    assert all(CARD not in m for m in events)
    db.close()


def test_guest_live_fixture_places_order_and_guard_blocks(tmp_path):
    # Live fixture run: guest form -> Place order -> confirmation.
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    product_id = db.add_product(
        (SITE / "guest-product.html").as_uri(), "1234567",
        "Fixture", 100.0, quantity=1)
    task_id = db.create_task(
        product_id, None, dry_run=False, checkout_mode="guest",
        fulfillment="delivery",
        guest_details_enc=box.encrypt(json.dumps(GUEST)))
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", headless=True,
                        queue_timeout_seconds=10)
    final = asyncio.run(
        CheckoutWorker(db, settings=settings, box=box).run(task_id))
    assert final is TaskState.SUCCESS
    orders = db.conn.execute("SELECT * FROM orders").fetchall()
    assert len(orders) == 1
    assert orders[0]["order_number"] == "BBY-FIXTURE-001"
    db.close()

    # Max-price guard: total $49.99 over max $10 -> no order.
    db = Database(tmp_path / "bot2.db")
    product_id = db.add_product(
        (SITE / "guest-product.html").as_uri(), "1234567",
        "Fixture", 10.0, quantity=1)
    task_id = db.create_task(
        product_id, None, dry_run=False, checkout_mode="guest",
        fulfillment="delivery",
        guest_details_enc=box.encrypt(json.dumps(GUEST)))
    settings = Settings(db_path=tmp_path / "bot2.db",
                        log_dir=tmp_path / "logs", headless=True,
                        queue_timeout_seconds=10)
    final = asyncio.run(
        CheckoutWorker(db, settings=settings, box=box).run(task_id))
    assert final is TaskState.FAILED
    assert db.stats()["orders"] == 0
    db.close()
