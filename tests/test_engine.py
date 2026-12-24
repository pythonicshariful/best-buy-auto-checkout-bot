import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.engine import MultiAccountEngine, import_accounts_csv

SITE = Path(__file__).parent / "fixtures" / "site"


def make_engine(tmp_path, concurrency=5):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    settings = Settings(db_path=tmp_path / "bot.db", log_dir=tmp_path / "logs",
                        headless=True, concurrency=concurrency)
    return db, box, MultiAccountEngine(db, settings=settings, box=box)


def test_csv_import(tmp_path):
    db, box, _ = make_engine(tmp_path)
    text = ("email,password,group_name\n"
            "a@example.com,pw1,drop\n"
            "b@example.com,pw2,drop\n"
            "not-an-email,pw3,drop\n"
            "a@example.com,pw-new,drop\n")
    result = import_accounts_csv(db, box, text)
    assert result.created == 2 and result.updated == 1
    assert len(result.errors) == 1
    assert len(db.account_ids(group_name="drop")) == 2
    db.close()


def test_csv_import_without_master_key_rejects_passwords(tmp_path):
    db = Database(tmp_path / "bot.db")
    result = import_accounts_csv(db, None, "email,password\na@example.com,pw\n")
    assert result.created == 0 and result.errors
    db.close()


def test_ten_account_dry_run_batch(tmp_path):
    db, box, engine = make_engine(tmp_path, concurrency=5)
    account_ids = [
        db.add_account(f"user{i}@example.com", box.encrypt("pw"), "drop")
        for i in range(10)
    ]
    product_id = db.add_product(
        (SITE / "product.html").as_uri(), "1234567", "Fixture", 100.0)
    plan = engine.plan_batch(product_id, account_ids, dry_run=True,
                             concurrency=5)
    assert len(plan.task_ids) == 10 and plan.skipped_duplicate == []
    summary = asyncio.run(engine.run_batch(plan, concurrency=5))
    # Dry-run tasks end CANCELLED after cart verification, no orders.
    assert summary["tasks_by_state"] == {"CANCELLED": 10}
    assert summary["status"] == "finished"
    assert db.stats()["orders"] == 0
    db.close()


def test_duplicate_order_accounts_are_skipped(tmp_path):
    db, box, engine = make_engine(tmp_path)
    account_id = db.add_account("a@example.com", box.encrypt("pw"))
    product_id = db.add_product(
        (SITE / "product.html").as_uri(), "1234567", "Fixture", 100.0)
    first = engine.plan_batch(product_id, [account_id], dry_run=False,
                              payment_method="paypal")
    asyncio.run(engine.run_batch(first, concurrency=1))
    assert db.stats()["orders"] == 1
    second = engine.plan_batch(product_id, [account_id], dry_run=False)
    assert second.task_ids == []
    assert second.skipped_duplicate == [account_id]
    db.close()
