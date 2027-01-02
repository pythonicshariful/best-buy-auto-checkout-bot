"""Multi-account engine.

5,000 accounts can be stored and queued, but only `concurrency`
browser tasks run at once (the number comes from benchmarking the
client's Mac). Shared resources are deliberately shared: one proxy
pool with sticky leases, one serialised PayPal queue, one bounded
IMAP service. Each account also gets a lock so the same account can
never run two tasks at the same time, and the duplicate-order guard
skips accounts that already bought the product.
"""
from __future__ import annotations

import asyncio
import os
import csv
import io
import time
from dataclasses import dataclass, field

from .config import Settings
from .crypto import SecretBox
from .db import Database
from .imap_service import ImapService
from .paypal_queue import PayPalQueue
from .proxy_manager import ProxyManager
from .scheduler import TaskScheduler
from .state_machine import TaskState
from .tab_pool import TabPool, clamp_tab_count
from .worker import CheckoutWorker


@dataclass
class ImportResult:
    created: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)


def import_accounts_csv(db: Database, box: SecretBox | None,
                        text: str) -> ImportResult:
    """CSV with header: email,password,group_name (group optional).
    Passwords are encrypted before storage; without a master key any
    row carrying a password is rejected rather than stored in plain."""
    result = ImportResult()
    reader = csv.DictReader(io.StringIO(text.strip()))
    if not reader.fieldnames or "email" not in [f.strip() for f in reader.fieldnames]:
        result.errors.append("CSV must have an 'email' column")
        return result
    for line_no, row in enumerate(reader, start=2):
        email = (row.get("email") or "").strip()
        password = (row.get("password") or "").strip() or None
        group = (row.get("group_name") or "default").strip() or "default"
        if not email or "@" not in email:
            result.errors.append(f"line {line_no}: invalid email")
            continue
        if password and box is None:
            result.errors.append(
                f"line {line_no}: master key not set, password not stored")
            continue
        _, created = db.upsert_account(
            email, box.encrypt(password) if password and box else None, group)
        if created:
            result.created += 1
        else:
            result.updated += 1
    return result


MAX_CONCURRENCY = 50
# Planning figure per running task: each task launches its own
# persistent Chrome (separate browser process tree), and a heavy
# retail page costs several hundred MB. See MAC.md for sources.
MB_PER_TASK = 800
RESERVED_MB = 4096  # macOS + dashboard + the client's own apps


def clamp_concurrency(value: int | None, default: int) -> int:
    """Concurrency is a RAM decision, not an account-count decision.
    Clamp every entry point (env, dashboard, API) to a sane range."""
    chosen = default if value is None else value
    return max(1, min(MAX_CONCURRENCY, int(chosen)))


def recommended_concurrency(ram_gb: float) -> int:
    """Max-open guidance for a MacBook of the given unified memory."""
    usable_mb = ram_gb * 1024 - RESERVED_MB
    return clamp_concurrency(int(usable_mb // MB_PER_TASK), 1)


@dataclass
class BatchPlan:
    batch_id: int
    task_ids: list[int]
    skipped_duplicate: list[int]


class MultiAccountEngine:
    def __init__(self, db: Database, settings: Settings | None = None,
                 box: SecretBox | None = None):
        self.db = db
        self.settings = settings or Settings.from_env()
        self.box = box
        self.proxy_manager = ProxyManager()
        self.imap_service = ImapService()
        self.paypal_queue = PayPalQueue(
            parallelism=self.settings.payment_parallelism)
        self.scheduler = TaskScheduler(
            concurrency=clamp_concurrency(self.settings.concurrency, 20))
        self._account_locks: dict = {}
        self._active_tab_pool: TabPool | None = None

    def tab_pool_stats(self) -> dict | None:
        pool = self._active_tab_pool
        return pool.stats() if pool is not None else None

    def plan_batch(self, product_id: int, account_ids: list[int],
                   dry_run: bool = True, concurrency: int | None = None,
                   priority: int = 0,
                   tab_count: int | None = None,
                   payment_method: str = "card") -> BatchPlan:
        if tab_count is not None:
            concurrency = clamp_tab_count(tab_count)
        else:
            concurrency = clamp_concurrency(concurrency,
                                            self.settings.concurrency)
        batch_id = self.db.create_batch(product_id, dry_run, concurrency)
        row = self.db.conn.execute(
            "SELECT site FROM products WHERE id=?",
            (product_id,)).fetchone()
        product_site = (row["site"] if row else "bestbuy") or "bestbuy"
        task_ids, skipped = [], []
        # One task per account per batch, even if the caller repeats
        # ids (group + explicit list overlaps happen at 5,000 scale).
        for account_id in dict.fromkeys(account_ids):
            if self.db.has_successful_order(account_id, product_id):
                skipped.append(account_id)
                continue
            task_id = self.db.create_task(
                product_id, account_id, dry_run=dry_run, priority=priority,
                payment_method=payment_method, site=product_site)
            self.db.add_task_to_batch(batch_id, task_id)
            task_ids.append(task_id)
        return BatchPlan(batch_id=batch_id, task_ids=task_ids,
                         skipped_duplicate=skipped)

    async def run_batch(self, plan: BatchPlan,
                        concurrency: int | None = None,
                        tab_count: int | None = None) -> dict:
        """Run every planned task through the scheduler and wait for all.

        With tab_count set (dashboard batch panel), tasks run as
        tabs: one shared browser, tab_count isolated contexts at
        once (clamped 1-20, presets 10/20). Without it, the old
        one-browser-per-task path runs unchanged.
        """
        pool: TabPool | None = None
        # Default batch = one visible Chrome profile per
        # account (operator 2026-12-24: 2 accounts = 2
        # Chromes open). Tab pool only if BOT_TAB_POOL=1.
        if tab_count is not None and \
                os.getenv("BOT_TAB_POOL") == "1":
            tabs = clamp_tab_count(tab_count)
            self.scheduler = TaskScheduler(concurrency=tabs)
            pool = TabPool(tabs, headless=self.settings.headless,
                           channel=self.settings.browser_channel)
            self._active_tab_pool = pool
        elif tab_count is not None:
            self.scheduler = TaskScheduler(
                concurrency=clamp_tab_count(tab_count))
        elif concurrency:
            self.scheduler = TaskScheduler(
                concurrency=clamp_concurrency(concurrency,
                                              self.settings.concurrency))
        self.db.set_batch_status(plan.batch_id, "running")
        started = time.time()
        try:
            handles = []
            for task_id in plan.task_ids:
                handles.append(await self.scheduler.submit(
                    task_id,
                    lambda tid=task_id: self._run_one(tid, tab_pool=pool)))
            if handles:
                await asyncio.gather(*handles, return_exceptions=True)
        finally:
            if pool is not None:
                await pool.close()
        self.db.set_batch_status(plan.batch_id, "finished")
        summary = self.db.batch_summary(plan.batch_id) or {}
        summary["tab_pool"] = self.tab_pool_stats()
        summary["elapsed_seconds"] = round(time.time() - started, 2)
        summary["skipped_duplicate_accounts"] = plan.skipped_duplicate
        if pool is not None:
            summary["tab_pool"] = pool.stats()
        return summary

    def preflight(self, account_count: int,
                  concurrency: int | None = None) -> dict:
        """Scale warnings before a batch starts: proxy pool smaller
        than concurrency means some tasks fall back to the local IP
        (or fail outright when BOT_REQUIRE_PROXY is on)."""
        concurrency = clamp_concurrency(concurrency,
                                        self.settings.concurrency)
        proxies = self.proxy_manager.stats()
        warnings = []
        if proxies["total"] == 0:
            warnings.append(
                "no proxies loaded: every task runs on the local IP")
        elif proxies["available"] < concurrency:
            warnings.append(
                f"only {proxies['available']} proxies available for "
                f"concurrency {concurrency}: extra tasks wait or use "
                "the local IP")
        return {"accounts": account_count, "concurrency": concurrency,
                "proxies": proxies, "warnings": warnings}

    async def run_task(self, task_id: int) -> TaskState:
        """Run one existing task (dashboard Run button)."""
        return await self._run_one(task_id)

    async def _run_one(self, task_id: int,
                       tab_pool: TabPool | None = None) -> TaskState:
        task = self.db.get_task(task_id)
        if task is None:
            return TaskState.FAILED
        lock_key = task["account_id"] or f"guest-{task_id}"
        lock = self._account_locks.setdefault(lock_key, asyncio.Lock())
        try:
            async with lock:
                worker = CheckoutWorker(
                    self.db, settings=self.settings, box=self.box,
                    proxy_manager=self.proxy_manager,
                    imap_service=self.imap_service,
                    paypal_queue=self.paypal_queue, tab_pool=tab_pool)
                return await worker.run(task_id)
        finally:
            # 5,000 accounts must not leave 5,000 locks behind.
            if not lock.locked():
                self._account_locks.pop(lock_key, None)

    def kill_all(self) -> int:
        return self.scheduler.kill_all()
