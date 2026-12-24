#!/usr/bin/env python3
"""Concurrency benchmark against the local fixture site.

Run this on the client's Mac to pick BOT_CONCURRENCY from evidence:
try 10, 25, 50 concurrent dry-run tasks and watch elapsed time and
peak memory. Fixture pages are lighter than bestbuy.com, so treat the
result as an upper bound, not a promise.

Usage: .venv/bin/python scripts/benchmark.py --accounts 50 --concurrency 10
"""
from __future__ import annotations

import argparse
import asyncio
import resource
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.engine import MultiAccountEngine

SITE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "site"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--accounts", type=int, default=20)
    parser.add_argument("--concurrency", type=int, default=5)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "bench.db")
        box = SecretBox(generate_key())
        account_ids = [
            db.add_account(f"bench{i}@example.com", box.encrypt("pw"), "bench")
            for i in range(args.accounts)
        ]
        product_id = db.add_product(
            (SITE / "product.html").as_uri(), "1234567", "Fixture", 100.0)
        settings = Settings(db_path=Path(tmp) / "bench.db",
                            log_dir=Path(tmp) / "logs", headless=True,
                            concurrency=args.concurrency)
        engine = MultiAccountEngine(db, settings=settings, box=box)
        plan = engine.plan_batch(product_id, account_ids, dry_run=True,
                                 concurrency=args.concurrency)
        started = time.time()
        summary = await engine.run_batch(plan, concurrency=args.concurrency)
        elapsed = time.time() - started
        peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        print(f"accounts={args.accounts} concurrency={args.concurrency}")
        print(f"states={summary['tasks_by_state']}")
        print(f"elapsed={elapsed:.1f}s  per-task={elapsed / max(1, args.accounts):.2f}s")
        print(f"peak RSS (parent process)={peak_mb:.0f} MB "
              "(browser child processes not included)")
        db.close()


if __name__ == "__main__":
    asyncio.run(main())
