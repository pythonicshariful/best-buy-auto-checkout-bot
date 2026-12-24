"""Tab pool: 10-20 account tasks at once as tabs, not 10-20 Chromes.

Design choice (2026-12-21, user clarified 5,000 accounts never run
at once; 10-20 simultaneous tabs is enough):

One shared browser process, one *isolated browser context* per task,
one tab (page) per context. Tabs inside a single Chrome profile
share cookies, so plain tabs would mix accounts up; Playwright
browser contexts do not share cookies/localStorage, which keeps the
per-account session isolation the client asked for while costing
one browser process tree instead of 10-20.

Per-account proxy still works, and better than profile mode: the
proxy is set per context, so each tab can use a different proxy
(profile-launch proxy is Chrome-wide). Captcha solver config is
per account/profile in the worker and is unaffected.

Attach mode (CDP to a hand-launched Chrome) is deliberately NOT
used here: contexts created over CDP do not reliably isolate, and
the hand-launched profile's sign-in belongs to one account. Single
task Run keeps the attach path unchanged; batches use the pool.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from .browser_session import BrowserSession, context_kwargs, launch_browser

MAX_TABS = 20
DEFAULT_TABS = 10


def clamp_tab_count(value: int | None,
                    default: int = DEFAULT_TABS) -> int:
    """Tabs are a RAM decision: hard range 1-20 for tab mode."""
    chosen = default if value is None else value
    return max(1, min(MAX_TABS, int(chosen)))


class TabPool:
    """Bounded pool of simultaneous tabs in one shared browser.

    A slot is held from context creation until the session closes;
    exceptions anywhere release it (no slot leak). ``session_factory``
    is injectable for tests that do not need a real browser.
    """

    def __init__(self, max_tabs: int | None = DEFAULT_TABS, *,
                 headless: bool = True, channel: str | None = "chrome",
                 session_factory: Callable[..., Awaitable[object]] | None = None):
        self.max_tabs = clamp_tab_count(max_tabs)
        self.headless = headless
        self.channel = channel
        self._session_factory = session_factory
        self._semaphore = asyncio.Semaphore(self.max_tabs)
        self._playwright = None
        self._browser = None
        self._browser_lock = asyncio.Lock()
        self._closed = False
        self.open_tabs = 0
        self.max_open_seen = 0
        self.waiting = 0
        self.total_opened = 0

    def stats(self) -> dict:
        return {"max_tabs": self.max_tabs, "open_tabs": self.open_tabs,
                "waiting": self.waiting,
                "max_open_seen": self.max_open_seen,
                "total_opened": self.total_opened}

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Hold one tab slot; the (max_tabs+1)-th caller waits."""
        if self._closed:
            raise RuntimeError("tab pool is closed")
        self.waiting += 1
        try:
            await self._semaphore.acquire()
        finally:
            self.waiting -= 1
        self.open_tabs += 1
        self.total_opened += 1
        self.max_open_seen = max(self.max_open_seen, self.open_tabs)
        try:
            yield
        finally:
            self.open_tabs -= 1
            self._semaphore.release()

    async def _ensure_browser(self):
        async with self._browser_lock:
            if self._browser is None:
                if self._closed:
                    raise RuntimeError("tab pool is closed")
                self._playwright, self._browser = await launch_browser(
                    headless=self.headless, channel=self.channel)
            return self._browser

    async def open_session(self, *, proxy: dict | None = None,
                           storage_state: dict | None = None,
                           default_timeout_ms: int = 30_000):
        """Open one isolated tab; caller must close the session.

        The slot is released by session.close(), including when the
        worker fails part-way (its cleanup always closes).
        """
        if self._closed:
            raise RuntimeError("tab pool is closed")
        self.waiting += 1
        try:
            await self._semaphore.acquire()
        finally:
            self.waiting -= 1
        self.open_tabs += 1
        self.total_opened += 1
        self.max_open_seen = max(self.max_open_seen, self.open_tabs)
        released = False

        def _release() -> None:
            nonlocal released
            if not released:
                released = True
                self.open_tabs -= 1
                self._semaphore.release()

        try:
            if self._session_factory is not None:
                session = await self._session_factory(
                    proxy=proxy, storage_state=storage_state,
                    default_timeout_ms=default_timeout_ms,
                    on_close=_release)
                return session
            browser = await self._ensure_browser()
            kwargs = context_kwargs(proxy=proxy,
                                    storage_state=storage_state)
            context = await browser.new_context(**kwargs)
            try:
                context.set_default_timeout(default_timeout_ms)
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', "
                    "{get: () => undefined});")
                page = await context.new_page()
            except Exception:
                await context.close()
                raise
            return BrowserSession(
                headless=self.headless, proxy=proxy,
                storage_state=storage_state,
                default_timeout_ms=default_timeout_ms,
                channel=self.channel,
                external_context=context, external_page=page,
                on_close=_release)
        except Exception:
            _release()
            raise

    async def close(self) -> None:
        """Shut the shared browser down. Sessions should already be
        closed by their workers; this never kills other Chromes."""
        self._closed = True
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
