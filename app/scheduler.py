"""Async task scheduler with a hard concurrency cap and a kill switch.

5,000 accounts may be stored, but only `concurrency` browser tasks run
at once; the rest wait. The cap comes from benchmarking the client's
Mac, not from the account count.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


class TaskScheduler:
    def __init__(self, concurrency: int = 20):
        self.concurrency = concurrency
        self._semaphore = asyncio.Semaphore(concurrency)
        self._running: dict[int, asyncio.Task] = {}
        self._stopped = False

    async def submit(self, task_id: int,
                     factory: Callable[[], Awaitable[None]]) -> asyncio.Task:
        if self._stopped:
            raise RuntimeError("scheduler is stopped")

        async def _run() -> None:
            async with self._semaphore:
                await factory()

        task = asyncio.create_task(_run(), name=f"checkout-{task_id}")
        self._running[task_id] = task
        task.add_done_callback(lambda _t: self._running.pop(task_id, None))
        return task

    def cancel(self, task_id: int) -> bool:
        task = self._running.get(task_id)
        if task and not task.done():
            task.cancel()
            return True
        return False

    def kill_all(self) -> int:
        """Kill switch: cancel every running/queued task."""
        self._stopped = True
        count = 0
        for task in list(self._running.values()):
            if not task.done():
                task.cancel()
                count += 1
        return count

    def reset(self) -> None:
        self._stopped = False

    @property
    def running_count(self) -> int:
        return sum(1 for t in self._running.values() if not t.done())
