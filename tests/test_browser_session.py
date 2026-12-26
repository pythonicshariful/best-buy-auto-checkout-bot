import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from app.browser_session import BrowserSession


class FakePage:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0
        self.urls = []

    async def goto(self, url, wait_until=None, timeout=None):
        self.urls.append(url)
        if url == "about:blank":
            return  # navigation reset between retries
        self.calls += 1
        if self.calls <= self.failures:
            raise Exception(
                "Page.goto: net::ERR_HTTP2_PROTOCOL_ERROR at " + url)

    async def wait_for_load_state(self, state, timeout=None):
        pass


def test_goto_retries_connection_errors():
    session = BrowserSession()
    session.page = FakePage(failures=2)
    asyncio.run(session.goto("https://example.com", retry_delay=0))
    assert session.page.calls == 3


def test_goto_gives_up_after_retries():
    session = BrowserSession()
    session.page = FakePage(failures=99)
    with pytest.raises(Exception, match="ERR_HTTP2"):
        asyncio.run(session.goto("https://example.com", retry_delay=0))
    assert session.page.calls == 3
    # Stalled navigation is cancelled via about:blank between
    # retries, so the next goto does not queue behind it.
    assert session.page.urls.count("about:blank") == 2


class FakeClosable:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


def test_cdp_close_only_closes_own_tab(monkeypatch):
    monkeypatch.setenv("BOT_KEEP_TAB_OPEN", "0")
    session = BrowserSession(cdp_url="http://127.0.0.1:9222")
    session.page = FakeClosable()
    session.context = FakeClosable()
    session._browser = FakeClosable()
    page, context, browser = (session.page, session.context,
                              session._browser)
    asyncio.run(session.close())
    assert page.closed
    # The user's hand-launched Chrome must stay open.
    assert not context.closed
    assert not browser.closed


def test_cdp_never_saves_profile_cookies():
    session = BrowserSession(cdp_url="http://127.0.0.1:9222")
    session.context = FakeClosable()
    assert asyncio.run(session.save_storage_state()) is None


def test_clean_url_strips_tracking_params():
    from app.browser_session import clean_url
    url = ("https://www.bestbuy.com/product/x/sku/6182923"
           "?utm_source=meta&utm_medium=feed&fs=tq2v9i")
    assert clean_url(url) == \
        "https://www.bestbuy.com/product/x/sku/6182923"
    assert clean_url("https://example.com/p?a=1&utm_x=2") == \
        "https://example.com/p?a=1"
    assert clean_url("file:///tmp/product.html") == \
        "file:///tmp/product.html"


def test_cdp_tab_stays_open_by_default(monkeypatch):
    monkeypatch.delenv("BOT_KEEP_TAB_OPEN", raising=False)
    session = BrowserSession(cdp_url="http://127.0.0.1:9222")
    session.page = FakeClosable()
    session.context = FakeClosable()
    page = session.page
    asyncio.run(session.close())
    # Checkout tab must not close at task end (2026-12-26).
    assert not page.closed
