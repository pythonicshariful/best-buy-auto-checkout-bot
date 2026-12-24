"""Stock monitor: one shared monitor per product, not one per account.

DOM signal is primary. Earlier live checks showed Best Buy's buttonstate
API is location-dependent, so an API signal is only a cross-check.

Queue reality (researched 2026-12-21): for high-demand items Best Buy
puts the buyer in a virtual line -- the Add to Cart button greys out
("Please wait...") with a countdown, then turns yellow again when the
buyer's turn arrives; admission is bound to the session/IP, refreshing
or switching IP loses the place, and after admission a verification
code (email for this client) may be demanded before checkout. The
helpers below classify that state from page text so the worker can
hold the session instead of refreshing or re-clicking.
"""
from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum


@dataclass
class StockSignal:
    sku: str | None
    in_stock: bool
    price: float | None = None
    source: str = "dom"
    queue_state: str = "unknown"


class QueueState(str, Enum):
    WAITING = "waiting"        # in line; hold session, do not refresh
    ADMITTED = "admitted"      # turn arrived; add to cart now
    SOLD_OUT = "sold_out"      # queue ended / item gone
    VERIFY = "verify"          # admitted but code demanded first
    UNKNOWN = "unknown"


_WAITING_PATTERNS = [
    r"you'?re in line", r"waiting room", r"please wait",
    r"high demand", r"in the queue", r"your place in line",
    r"estimated wait", r"don'?t (refresh|close|leave)",
]
_ADMITTED_PATTERNS = [
    r"it'?s your turn", r"your turn", r"you'?re up",
    r"add to cart", r"buy now",
]
_SOLD_OUT_PATTERNS = [
    r"sold out", r"out of stock", r"no longer available",
    r"item (is )?unavailable", r"coming soon",
]
_VERIFY_PATTERNS = [
    r"verification code", r"one more step", r"enter the code",
    r"we sent a code", r"security code",
]
_WAIT_ESTIMATE_RE = re.compile(
    r"(?:estimated wait|wait time|about|approximately)\D{0,20}"
    r"(\d+)\s*(second|minute|hour)s?", re.IGNORECASE)
_COUNTDOWN_RE = re.compile(r"\b(\d{1,2}):([0-5]\d)(?::([0-5]\d))?\b")


def detect_queue_state(text: str, url: str = "") -> QueueState:
    """Classify queue state from visible page text (and URL).

    Order matters: a verification demand after admission must win over
    generic queue wording, and sold-out must win over a stale
    'add to cart' elsewhere on the page (carousels)."""
    lowered = (text or "").lower()
    if any(re.search(p, lowered) for p in _VERIFY_PATTERNS):
        return QueueState.VERIFY
    if any(re.search(p, lowered) for p in _SOLD_OUT_PATTERNS) and \
            not any(re.search(p, lowered) for p in _WAITING_PATTERNS):
        return QueueState.SOLD_OUT
    if any(re.search(p, lowered) for p in _WAITING_PATTERNS):
        # Greyed "Please wait" button with no live Add to Cart.
        if "add to cart" not in lowered or "please wait" in lowered:
            return QueueState.WAITING
    if any(re.search(p, lowered) for p in _ADMITTED_PATTERNS):
        return QueueState.ADMITTED
    return QueueState.UNKNOWN


def parse_wait_estimate_seconds(text: str) -> int | None:
    """Estimated queue wait in seconds from 'about 5 minutes' style
    text or an mm:ss / hh:mm:ss countdown; None when not shown
    (Best Buy often publishes no estimate)."""
    match = _WAIT_ESTIMATE_RE.search(text or "")
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        return amount * {"second": 1, "minute": 60, "hour": 3600}[unit]
    match = _COUNTDOWN_RE.search(text or "")
    if match:
        first, second, third = match.groups()
        if third is not None:
            return int(first) * 3600 + int(second) * 60 + int(third)
        return int(first) * 60 + int(second)
    return None


def backoff_seconds(attempt: int, base: float = 2.0, cap: float = 120.0) -> float:
    return min(cap, base * (2 ** attempt))


class StockMonitor:
    def __init__(self, check: Callable[[], Awaitable[StockSignal]],
                 poll_seconds: float = 5.0):
        self._check = check
        self.poll_seconds = poll_seconds
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_until_stock(self, timeout_seconds: float | None = None) -> StockSignal | None:
        failures = 0
        deadline = None
        if timeout_seconds:
            deadline = asyncio.get_event_loop().time() + timeout_seconds
        while not self._stop.is_set():
            if deadline and asyncio.get_event_loop().time() > deadline:
                return None
            try:
                signal = await self._check()
                failures = 0
                if signal.in_stock:
                    return signal
                # Jitter so many product monitors do not poll in
                # lockstep (synchronised bursts look bot-like).
                await asyncio.sleep(
                    self.poll_seconds * random.uniform(0.8, 1.2))
            except Exception:
                failures += 1
                await asyncio.sleep(backoff_seconds(failures))
        return None
