"""Serialised PayPal confirmation.

All orders use the client's own PayPal account, so confirmations queue
up: only a few run at once, the rest hold at the redirect step. The
PayPal password is never stored; the session lives in the local browser
profile, and a security check parks the task as NEEDS_MANUAL.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


class PayPalQueue:
    def __init__(self, parallelism: int = 1):
        self._semaphore = asyncio.Semaphore(parallelism)
        self._waiting = 0

    @property
    def waiting(self) -> int:
        return self._waiting

    async def confirm(self, action: Callable[[], Awaitable[T]]) -> T:
        self._waiting += 1
        try:
            async with self._semaphore:
                return await action()
        finally:
            self._waiting -= 1
