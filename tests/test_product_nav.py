"""Product-page navigation recovery + guest profile pool tests.

Live failure 2026-12-26: guest dry-run homepage warm-up ok, then
product goto (SKU-only URL) timed out 20s on every retry and the
task parked NEEDS_MANUAL before cart/checkout. These tests prove
the recovery ladder order and the reusable guest profile pool
with fakes; they do not prove live bestbuy.com navigation.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import generate_key
from app.db import Database
from app.worker import CheckoutWorker, NeedsManual

PRODUCT = {"url": "https://www.bestbuy.com/site/-/1498843.p",
           "sku": "1498843", "quantity": 1}
TASK = {"id": 1, "checkout_mode": "guest"}


class FakePage:
    url = "https://www.bestbuy.com/"


class FakeSession:
    """goto fails for the product URL, succeeds elsewhere."""

    def __init__(self, fail_product=True):
        self.page = FakePage()
        self.fail_product = fail_product
        self.visited = []

    async def goto(self, url, attempts=3, timeout_ms=20_000,
                   retry_delay=2.0):
        self.visited.append(url)
        if self.fail_product and "1498843" in url:
            raise TimeoutError(
                "Page.goto: Timeout 20000ms exceeded")
        self.page.url = url


def make_worker(tmp_path, **settings_kw):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key(), **settings_kw)
    db = Database(settings.db_path)
    db.log_event = lambda *a, **k: None  # no task row in fakes
    return CheckoutWorker(db, settings=settings)


def test_product_nav_recovers_via_search(tmp_path):
    worker = make_worker(tmp_path)
    worker.session = FakeSession(fail_product=True)
    searched = []

    async def fake_search(task, product):
        searched.append(product["sku"])
        worker.session.page.url = PRODUCT["url"]
        return True

    worker._search_click_through = fake_search
    asyncio.run(worker._goto_product(TASK, PRODUCT))
    # direct failed, homepage reload + direct failed, search won.
    assert searched == ["1498843"]
    assert worker.session.visited.count(PRODUCT["url"]) == 2
    assert "https://www.bestbuy.com/" in worker.session.visited


def test_product_nav_direct_success_no_search(tmp_path):
    worker = make_worker(tmp_path)
    worker.session = FakeSession(fail_product=False)

    async def fake_search(task, product):  # pragma: no cover
        raise AssertionError("search must not run")

    worker._search_click_through = fake_search
    asyncio.run(worker._goto_product(TASK, PRODUCT))
    assert worker.session.visited == [PRODUCT["url"]]


def test_product_nav_all_fail_raises_needs_manual(tmp_path):
    worker = make_worker(tmp_path)
    worker.session = FakeSession(fail_product=True)

    async def fake_search(task, product):
        return False

    worker._search_click_through = fake_search
    try:
        asyncio.run(worker._goto_product(TASK, PRODUCT))
    except NeedsManual as exc:
        assert "product page would not load" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected NeedsManual")


def test_guest_profile_pool_slots_and_release(tmp_path):
    async def scenario():
        w1 = make_worker(tmp_path)
        w2 = make_worker(tmp_path)
        d1, s1 = await w1._acquire_guest_profile(TASK)
        d2, s2 = await w2._acquire_guest_profile(TASK)
        assert d1 is not None and d2 is not None
        assert d1 != d2 and s1 != s2
        assert d1.name.startswith("guest-")
        w1._release_guest_profile()
        w3 = make_worker(tmp_path)
        d3, s3 = await w3._acquire_guest_profile(TASK)
        assert d3 == d1  # freed slot is reused, profile ages
        w2._release_guest_profile()
        w3._release_guest_profile()

    asyncio.run(scenario())


def test_guest_profile_pool_disabled(tmp_path):
    worker = make_worker(tmp_path, guest_profiles=0)
    assert asyncio.run(
        worker._acquire_guest_profile(TASK)) is None
