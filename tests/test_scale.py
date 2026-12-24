import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.engine import (MultiAccountEngine, clamp_concurrency,
                        recommended_concurrency)
from app.proxy_manager import Proxy, ProxyManager, parse_proxy_list


def test_recommended_concurrency_by_ram():
    assert recommended_concurrency(8) <= 10
    assert 10 <= recommended_concurrency(16) <= 20
    assert recommended_concurrency(24) > recommended_concurrency(16)
    assert recommended_concurrency(32) <= 50
    assert recommended_concurrency(128) == 50  # hard cap


def test_clamp_concurrency():
    assert clamp_concurrency(None, 20) == 20
    assert clamp_concurrency(0, 20) == 1
    assert clamp_concurrency(5000, 20) == 50


def test_proxy_rotation_is_least_recently_used():
    manager = ProxyManager([Proxy("a", 1), Proxy("b", 2), Proxy("c", 3)])
    seen = []
    for task_id in range(6):
        proxy = manager.acquire(task_id)
        seen.append(proxy.host)
        manager.release(proxy)
    assert seen == ["a", "b", "c", "a", "b", "c"]


def test_proxy_lease_expiry_and_stats():
    manager = ProxyManager([Proxy("a", 1)], lease_ttl_seconds=0.05)
    assert manager.acquire(1) is not None
    time.sleep(0.06)
    # Expired lease is reaped; proxy can be leased again.
    assert manager.acquire(2) is not None
    stats = manager.stats()
    assert stats["total"] == 1 and stats["leased"] == 1


def test_proxy_failure_backoff_grows():
    manager = ProxyManager([Proxy("a", 1)])
    proxy = manager.acquire(1)
    manager.release(proxy, failed=True, cooldown_seconds=60)
    assert manager.acquire(2) is None
    assert manager.stats()["cooling_down"] == 1


def test_parse_proxy_list_dedupes_and_validates():
    proxies, errors = parse_proxy_list(
        "1.2.3.4:8080\n1.2.3.4:8080\nsocks5://u:p@5.6.7.8:1080\n"
        "bad line\n1.2.3.4:99999\nftp://1.2.3.4:21\n")
    assert len(proxies) == 2
    assert len(errors) == 3


def test_plan_batch_dedupes_accounts_and_clamps(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", concurrency=20)
    engine = MultiAccountEngine(db, settings=settings, box=box)
    ids = [db.add_account(f"u{i}@example.com", box.encrypt("pw"), "drop")
           for i in range(3)]
    product_id = db.add_product("https://example.com/p", "1", "P", 10.0)
    plan = engine.plan_batch(product_id, ids + ids, concurrency=9999)
    assert len(plan.task_ids) == 3
    summary = db.batch_summary(plan.batch_id)
    assert summary["concurrency"] == 50
    db.close()


def test_preflight_warns_when_proxies_short(tmp_path):
    db = Database(tmp_path / "bot.db")
    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs", concurrency=10)
    engine = MultiAccountEngine(db, settings=settings)
    report = engine.preflight(account_count=5000, concurrency=10)
    assert report["accounts"] == 5000
    assert report["warnings"]  # no proxies loaded
    engine.proxy_manager.add(Proxy("a", 1))
    report = engine.preflight(account_count=5000, concurrency=10)
    assert "only 1 proxies" in report["warnings"][0]
    db.close()
