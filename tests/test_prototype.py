"""One-account prototype against the local fixture site.

This proves the worker walks the full state machine with a real
browser. It does NOT prove anything about live bestbuy.com — that
needs the client's Mac, account, proxy and a real product.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.selectors import PageKind, detect_page_kind
from app.state_machine import TaskState
from app.worker import CheckoutWorker

SITE = Path(__file__).parent / "fixtures" / "site"


def make_worker(tmp_path, dry_run=True, max_price=100.0):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    account_id = db.add_account("buyer@example.com", box.encrypt("pw"))
    db.conn.execute(
        "INSERT INTO addresses(account_id, name, line1, line2, city, state, zip)"
        " VALUES (?, 'Buyer', '123 Main Street', 'Suite B', 'Buffalo', 'NY', '14201')",
        (account_id,))
    db.conn.commit()
    product_id = db.add_product(
        (SITE / "product.html").as_uri(), "1234567", "Fixture Headphones",
        max_price, quantity=1)
    task_id = db.create_task(product_id, account_id, dry_run=dry_run,
                             payment_method="paypal")
    settings = Settings(db_path=tmp_path / "bot.db", log_dir=tmp_path / "logs",
                        headless=True, queue_timeout_seconds=10)
    return db, CheckoutWorker(db, settings=settings, box=box), task_id, account_id


def test_page_kind_detection():
    assert detect_page_kind("https://x/cart", "Your Cart $5") is PageKind.CART
    assert detect_page_kind("https://x/p", "You're in line, please wait") is PageKind.QUEUE
    assert detect_page_kind("https://www.paypal.com/checkout", "Pay") is PageKind.PAYPAL
    assert detect_page_kind("https://x/p", "Verify you are human") is PageKind.MANUAL


def test_dry_run_stops_before_payment(tmp_path):
    db, worker, task_id, account_id = make_worker(tmp_path, dry_run=True)
    final = asyncio.run(worker.run(task_id))
    assert final is TaskState.CANCELLED
    events = [e["message"] for e in db.list_events(task_id)]
    assert any("dry-run complete" in m for m in events)
    assert db.stats()["orders"] == 0
    # Session was saved back to the vault for the next task.
    row = db.conn.execute(
        "SELECT storage_state_enc FROM accounts WHERE id=?",
        (account_id,)).fetchone()
    assert row["storage_state_enc"]
    db.close()


def test_live_fixture_run_places_order(tmp_path):
    db, worker, task_id, _ = make_worker(tmp_path, dry_run=False)
    final = asyncio.run(worker.run(task_id))
    assert final is TaskState.SUCCESS
    orders = db.conn.execute("SELECT * FROM orders").fetchall()
    assert len(orders) == 1
    assert orders[0]["order_number"] == "BBY-FIXTURE-001"
    assert orders[0]["total"] == 49.99
    db.close()


def test_price_guardrail_blocks_payment(tmp_path):
    db, worker, task_id, _ = make_worker(tmp_path, dry_run=False, max_price=10.0)
    final = asyncio.run(worker.run(task_id))
    assert final is TaskState.FAILED
    assert db.stats()["orders"] == 0
    db.close()
