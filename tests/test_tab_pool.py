import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.engine import MultiAccountEngine
from app.tab_pool import TabPool, clamp_tab_count

SITE = Path(__file__).parent / "fixtures" / "site"


def test_clamp_tab_count():
    assert clamp_tab_count(None) == 10
    assert clamp_tab_count(10) == 10
    assert clamp_tab_count(20) == 20
    assert clamp_tab_count(21) == 20
    assert clamp_tab_count(5000) == 20
    assert clamp_tab_count(0) == 1


def test_slot_limit_waits_and_releases_on_exception():
    async def main():
        pool = TabPool(20)
        entered = 0
        peak = 0

        async def hold(fail=False):
            nonlocal entered, peak
            async with pool.slot():
                entered += 1
                peak = max(peak, pool.open_tabs)
                await asyncio.sleep(0.05)
                if fail:
                    raise ValueError("boom")

        # 25 contenders, 20 slots: peak never exceeds 20, all finish.
        results = await asyncio.gather(
            *[hold(fail=(i == 3)) for i in range(25)],
            return_exceptions=True)
        assert entered == 25
        assert peak == 20
        assert pool.max_open_seen == 20
        assert pool.open_tabs == 0  # exception released its slot
        assert sum(isinstance(r, ValueError) for r in results) == 1
        await pool.close()

    asyncio.run(main())


def test_open_session_failure_releases_slot():
    async def main():
        async def bad_factory(**kwargs):
            raise RuntimeError("context failed")

        pool = TabPool(2, session_factory=bad_factory)
        for _ in range(3):  # would deadlock if slots leaked
            try:
                await pool.open_session()
            except RuntimeError:
                pass
        assert pool.open_tabs == 0
        await pool.close()

    asyncio.run(main())


def test_contexts_do_not_share_cookies():
    async def main():
        pool = TabPool(2, headless=True, channel=None)
        try:
            a = await pool.open_session()
            b = await pool.open_session()
            await a.page.goto((SITE / "product.html").as_uri())
            await b.page.goto((SITE / "product.html").as_uri())
            await a.context.add_cookies([{
                "name": "account", "value": "a-only",
                "domain": ".example.com", "path": "/"}])
            cookies_a = await a.context.cookies()
            cookies_b = await b.context.cookies()
            assert any(c["name"] == "account" for c in cookies_a)
            assert not any(c["name"] == "account" for c in cookies_b)
            await a.close()
            await b.close()
            assert pool.open_tabs == 0
        finally:
            await pool.close()

    asyncio.run(main())


def test_twelve_account_batch_ten_tabs(tmp_path, monkeypatch):
    # Tab pool is opt-in (BOT_TAB_POOL=1); default is one Chrome
    # profile per account.
    monkeypatch.setenv("BOT_TAB_POOL", "1")
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", headless=True,
                        browser_channel="")
    engine = MultiAccountEngine(db, settings=settings, box=box)
    account_ids = [
        db.add_account(f"user{i}@example.com", box.encrypt("pw"), "drop")
        for i in range(12)
    ]
    product_id = db.add_product(
        (SITE / "product.html").as_uri(), "1234567", "Fixture", 100.0)
    plan = engine.plan_batch(product_id, account_ids, dry_run=True,
                             tab_count=10)
    summary = asyncio.run(engine.run_batch(plan, tab_count=10))
    assert summary["tasks_by_state"] == {"CANCELLED": 12}
    assert summary["tab_pool"]["max_tabs"] == 10
    assert 1 < summary["tab_pool"]["max_open_seen"] <= 10
    assert summary["tab_pool"]["total_opened"] == 12
    assert summary["tab_pool"]["open_tabs"] == 0
    assert db.stats()["orders"] == 0  # dry-run buys nothing
    db.close()
