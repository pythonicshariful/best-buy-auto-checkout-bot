"""One Playwright browser context per task.

The context is ephemeral; the account's cookies/localStorage come from
the Session Vault and are saved back at the end. A sticky proxy (when
configured) applies to the whole context for the task's whole life.
"""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    # Patchright is a drop-in Playwright fork that removes the
    # automation signals bot protection fingerprints (CDP leaks).
    # Best Buy stalls plain Playwright on product pages even with
    # installed Chrome + persistent profile (live 2026-12-17).
    from patchright.async_api import (Browser, BrowserContext, Page,
                                      async_playwright)
except ImportError:  # fixture/local testing without patchright
    from playwright.async_api import (Browser, BrowserContext, Page,
                                      async_playwright)

from .selectors import PageKind, detect_page_kind

_TRACKING_PARAMS = {"fs", "ref", "loc", "sb_share_source", "gclid",
                    "fbclid"}


def clean_url(url: str) -> str:
    """Drop tracking parameters (utm_*, feed ids) that can make the
    edge treat the navigation differently; keep everything else."""
    try:
        parts = urlparse(url)
    except Exception:
        return url
    if parts.scheme not in ("http", "https") or not parts.query:
        return url
    kept = [(k, v) for k, v in parse_qsl(parts.query)
            if not k.startswith("utm_") and k not in _TRACKING_PARAMS]
    return urlunparse(parts._replace(query=urlencode(kept)))


def context_kwargs(proxy: dict | None = None,
                   storage_state: dict | None = None) -> dict:
    """Shared context fingerprint for launched and tab-pool contexts."""
    kwargs: dict = {
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"),
        "viewport": {"width": 1600, "height": 900},
        "locale": "en-US",
        "timezone_id": "America/New_York",
    }
    if proxy:
        kwargs["proxy"] = proxy
    if storage_state:
        kwargs["storage_state"] = storage_state
    return kwargs


async def launch_browser(headless: bool = True,
                         channel: str | None = "chrome"):
    """Launch one browser process (tab pool shares it across tabs)."""
    playwright = await async_playwright().start()
    args = ["--disable-http2"]
    try:
        browser = await playwright.chromium.launch(
            headless=headless, channel=channel or None, args=args,
            chromium_sandbox=True)
    except Exception:
        if not channel:
            await playwright.stop()
            raise
        browser = await playwright.chromium.launch(
            headless=headless, args=args, chromium_sandbox=True)
    return playwright, browser


class BrowserSession:
    def __init__(self, headless: bool = True, proxy: dict | None = None,
                 storage_state: dict | None = None,
                 default_timeout_ms: int = 30_000,
                 channel: str | None = "chrome",
                 user_data_dir: str | None = None,
                 cdp_url: str | None = None,
                 external_context=None, external_page=None,
                 on_close=None):
        self.headless = headless
        self.channel = channel or None
        # Persistent on-disk profile per account: bot-protection
        # cookies/history accumulate across runs instead of every run
        # looking like a brand-new browser (which Best Buy stalls on
        # product pages; live 2026-12-17).
        self.user_data_dir = user_data_dir
        # Attach mode: connect to a Chrome the user launched by hand
        # (remote-debugging port) instead of launching one. That
        # browser carries no automation launch flags, which is the
        # point — bot-launched browsers were stalled on Best Buy
        # product pages while hand-launched Chrome loaded them
        # (live 2026-12-17). Proxy/storage_state/user_data_dir are
        # ignored in this mode; the attached profile's own sign-in
        # is used, and we never close the user's browser.
        self.cdp_url = cdp_url or None
        self.proxy = proxy
        self.storage_state = storage_state
        self.default_timeout_ms = default_timeout_ms
        self._playwright = None
        self._browser: Browser | None = None
        # Tab-pool mode: context/page belong to the pool's shared
        # browser. Closing closes only this tab's context (never
        # the shared browser) and releases the pool slot.
        self._external = external_context is not None
        self._on_close = on_close
        self.context: BrowserContext | None = external_context
        self.page: Page | None = external_page

    async def __aenter__(self) -> "BrowserSession":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def start(self) -> Page:
        if self._external:
            assert self.page is not None
            return self.page
        self._playwright = await async_playwright().start()
        if self.cdp_url:
            self._browser = await (
                self._playwright.chromium.connect_over_cdp(self.cdp_url))
            self.context = (self._browser.contexts[0]
                            if self._browser.contexts
                            else await self._browser.new_context())
            self.context.set_default_timeout(self.default_timeout_ms)
            # Dashboard-imported cookies still apply in attach mode:
            # without them the launched profile is signed out and
            # Best Buy stalls (live 2026-12-18, "Sign In" homepage).
            if self.storage_state:
                cookies = self.storage_state.get("cookies") or []
                if cookies:
                    await self.context.add_cookies(cookies)
            # A fresh tab of our own; never hijack a tab the user
            # is looking at, and no init-script fingerprint edits —
            # this browser must stay exactly as hand-launched.
            self.page = await self.context.new_page()
            return self.page
        args = [
            # Product-page requests die with ERR_HTTP2_PROTOCOL_ERROR
            # over HTTP/2 (attempts 1 and 8, live 2026-12-17);
            # HTTP/1.1 at least connects.
            "--disable-http2",
            # No AutomationControlled flag: Chrome banners it as an
            # unsupported command-line flag (seen live 2026-12-18)
            # and Patchright already removes the automation signals.
        ]
        # Headless Chromium's default UA says "HeadlessChrome",
        # which Best Buy's edge stalls on (live 2026-12-17).
        kwargs = context_kwargs(proxy=self.proxy)
        if self.user_data_dir:
            Path(self.user_data_dir).mkdir(parents=True, exist_ok=True)
            try:
                self.context = await (
                    self._playwright.chromium.launch_persistent_context(
                        self.user_data_dir, headless=self.headless,
                        channel=self.channel, args=args,
                        chromium_sandbox=True, **kwargs))
            except Exception:
                if not self.channel:
                    raise
                self.context = await (
                    self._playwright.chromium.launch_persistent_context(
                        self.user_data_dir, headless=self.headless,
                        args=args, chromium_sandbox=True, **kwargs))
            if self.storage_state:
                cookies = self.storage_state.get("cookies") or []
                if cookies:
                    await self.context.add_cookies(cookies)
        else:
            launch_kwargs: dict = {}
            if self.channel:
                launch_kwargs["channel"] = self.channel
            try:
                self._browser = await self._playwright.chromium.launch(
                    headless=self.headless, **launch_kwargs, args=args,
                    chromium_sandbox=True)
            except Exception:
                if not self.channel:
                    raise
                # Installed Chrome not found; bundled Chromium still
                # works for fixture/local testing.
                self._browser = await self._playwright.chromium.launch(
                    headless=self.headless, args=args,
                    chromium_sandbox=True)
            if self.storage_state:
                kwargs["storage_state"] = self.storage_state
            self.context = await self._browser.new_context(**kwargs)
        self.context.set_default_timeout(self.default_timeout_ms)
        await self.context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', "
            "{get: () => undefined});")
        self.page = (self.context.pages[0] if self.context.pages
                     else await self.context.new_page())
        return self.page

    async def close(self) -> None:
        if self._external:
            try:
                if self.context:
                    await self.context.close()
            except Exception:
                pass
            finally:
                self.context = self.page = None
                if self._on_close is not None:
                    self._on_close()
                    self._on_close = None
            return
        if self.cdp_url:
            # Attached to a hand-launched Chrome profile. The
            # checkout tab stays OPEN by default so the operator
            # can see exactly where the bot stopped and guide
            # selectors (asked 2026-12-26: "checkout page e giya
            # close hoye geche, ami chai close na hok"). Set
            # BOT_KEEP_TAB_OPEN=0 to close our tab at task end.
            # Never close the context/browser: that is the
            # profile's whole Chrome.
            if self.page and os.getenv(
                    "BOT_KEEP_TAB_OPEN", "1") == "0":
                try:
                    await self.page.close()
                except Exception:
                    pass
            if self._playwright:
                await self._playwright.stop()
            self.context = self._browser = self.page = None
            return
        if self.context:
            await self.context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()
        self.context = self._browser = self.page = None

    async def save_storage_state(self) -> dict | None:
        if self.cdp_url:
            # The attached profile is the user's whole Chrome
            # profile; never copy its cookies into the vault.
            return None
        if not self.context:
            return None
        return await self.context.storage_state()

    async def clear_cookies(self) -> None:
        if self.context:
            await self.context.clear_cookies()

    async def goto(self, url: str, retry_delay: float = 2.0,
                   attempts: int = 3,
                   timeout_ms: int = 20_000) -> None:
        assert self.page is not None
        url = clean_url(url)
        # The edge sometimes resets the first navigation; a short
        # retry usually lands. Only connection-level errors retry —
        # a page that loads (even a block page) is the caller's call.
        last_exc: Exception | None = None
        for attempt in range(max(1, attempts)):
            try:
                # "commit", not "domcontentloaded": the edge can hold
                # the document open indefinitely (30s timeout seen
                # live 2026-12-17) even though the page is usable.
                await self.page.goto(url, wait_until="commit",
                                     timeout=timeout_ms)
                try:
                    await self.page.wait_for_load_state(
                        "domcontentloaded", timeout=10_000)
                except Exception:
                    pass  # page may still be usable; caller checks kind
                return
            except Exception as exc:
                last_exc = exc
                if not any(marker in str(exc) for marker in (
                        "ERR_HTTP2", "ERR_CONNECTION", "ERR_NETWORK",
                        "ERR_TIMED_OUT", "net::", "Timeout")):
                    raise
                if attempt + 1 < attempts:
                    # A timed-out goto can leave a stalled navigation
                    # pending; the next goto then queues behind it
                    # and times out the same way (live 2026-12-26,
                    # product page x3). Park on about:blank first
                    # to cancel it before retrying.
                    try:
                        await self.page.goto(
                            "about:blank", wait_until="commit",
                            timeout=5_000)
                    except Exception:
                        pass
                    await asyncio.sleep(retry_delay * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    async def page_text(self) -> str:
        assert self.page is not None
        try:
            return await self.page.inner_text("body")
        except Exception:
            return ""

    async def kind(self) -> PageKind:
        assert self.page is not None
        return detect_page_kind(self.page.url, await self.page_text())

    async def screenshot(self, path: Path) -> str | None:
        if not self.page:
            return None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await self.page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception:
            return None

    async def dismiss_popups(self) -> None:
        """Close promo/recovery popups that block header clicks
        (live 2026-12-26: popup stopped the login flow). Also
        answer the country chooser: after cookies are cleared
        Best Buy shows 'Choose a country. Canada / United
        States' and nothing else works until US is picked
        (live 2026-12-27 cookie-clear test)."""
        assert self.page is not None
        try:
            text = await self.page_text()
            if "choose a country" in text.lower():
                await self.click_by_names(
                    [r"^united states$"], timeout_ms=5_000)
                await asyncio.sleep(2)
        except Exception:
            pass
        for sel in ("button[aria-label='Close']",
                    "[data-testid='close-button']",
                    "button.close"):
            try:
                loc = self.page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    await loc.click(timeout=2_000)
            except Exception:
                pass

    async def human_click_css(self, selector: str) -> bool:
        """Mouse-move in steps to the element, pause, press.
        Best Buy ignores instant/programmatic clicks on the
        Account menu and Continue button (live 2026-12-26)."""
        assert self.page is not None
        try:
            loc = self.page.locator(selector).first
            if not await loc.count():
                return False
            box = await loc.bounding_box()
            if not box:
                return False
            await self.page.mouse.move(
                box["x"] + box["width"] / 2,
                box["y"] + box["height"] / 2, steps=12)
            await asyncio.sleep(0.4)
            await self.page.mouse.down()
            await asyncio.sleep(0.1)
            await self.page.mouse.up()
            return True
        except Exception:
            return False

    async def human_click_by_name(self, pattern: str) -> bool:
        """human_click_css by accessible name / visible text."""
        assert self.page is not None
        import random
        try:
            await self.page.evaluate("window.scrollTo(0,0)")
        except Exception:
            pass
        await asyncio.sleep(1)
        loc = self.page.get_by_role(
            "button", name=pattern, exact=False).first
        if not await loc.count():
            loc = self.page.locator("button, a").filter(
                has_text=re.compile(pattern, re.IGNORECASE)).first
        try:
            if not (await loc.count() and await loc.is_visible()):
                return False
            box = await loc.bounding_box()
            if not box:
                await loc.click(timeout=5_000)
                return True
            x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
            y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
            await self.page.mouse.move(
                x - random.uniform(120, 260),
                y + random.uniform(40, 120), steps=8)
            await asyncio.sleep(random.uniform(0.2, 0.5))
            await self.page.mouse.move(x, y, steps=18)
            await asyncio.sleep(random.uniform(0.25, 0.6))
            await self.page.mouse.down()
            await asyncio.sleep(random.uniform(0.06, 0.14))
            await self.page.mouse.up()
            return True
        except Exception:
            return False

    async def click_by_names(self, name_patterns: list[str],
                             timeout_ms: int = 10_000) -> bool:
        """Click the first visible button/link whose accessible name
        matches one of the patterns. Returns False if none is found.
        .first() is deliberate: checkout renders TWO 'Place order'
        buttons (main + summary, live-captured), so a bare exact
        locator would strict-mode fail; main column is first."""
        assert self.page is not None
        for pattern in name_patterns:
            locator = self.page.get_by_role(
                "button", name=re.compile(pattern, re.IGNORECASE)).first
            try:
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
            locator = self.page.get_by_role(
                "link", name=re.compile(pattern, re.IGNORECASE)).first
            try:
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
        return False

    async def click_css(self, selectors: list[str],
                        timeout_ms: int = 10_000) -> bool:
        assert self.page is not None
        for selector in selectors:
            locator = self.page.locator(selector).first
            try:
                if await locator.count() and await locator.is_visible():
                    await locator.click(timeout=timeout_ms)
                    return True
            except Exception:
                continue
        return False

    async def click_css_popup(self, selectors, timeout_ms=8000):
        """Click and capture a popup window (PayPal opens a
        separate window, live 2026-12-22). Returns
        (clicked, popup_page_or_None)."""
        assert self.page is not None
        for selector in selectors:
            locator = self.page.locator(selector).first
            try:
                if not (await locator.count()
                        and await locator.is_visible()):
                    continue
            except Exception:
                continue
            try:
                async with self.page.expect_popup(
                        timeout=timeout_ms) as info:
                    await locator.click(timeout=timeout_ms)
                popup = await info.value
                await popup.wait_for_load_state(
                    "domcontentloaded", timeout=15000)
                return True, popup
            except Exception:
                # Click may have worked without a popup
                # (same-tab redirect).
                return True, None
        return False, None

    async def click_radio(self, label: str) -> bool:
        """Select a radio option by its visible label text
        (live sign-in method page, 2026-12-21)."""
        assert self.page is not None
        if label == "Use password":
            # Live selector operator 2026-12-24.
            try:
                loc = self.page.locator("#password-radio").first
                if await loc.count():
                    await loc.click(force=True)
                    return True
            except Exception:
                pass
        for locator in (
                self.page.get_by_role("radio", name=label).first,
                self.page.get_by_label(label).first,
                self.page.get_by_text(label, exact=False).first):
            try:
                if await locator.count() and await locator.is_visible():
                    await locator.click()
                    return True
            except Exception:
                continue
        return False

    async def click_label_patterns(self, patterns: list[str],
                                   timeout_ms: int = 5_000) -> bool:
        """Click a radio/label/option by visible text pattern
        (fulfillment options are usually labels, not buttons)."""
        assert self.page is not None
        for pattern in patterns:
            for locator in (
                    self.page.get_by_role(
                        "radio",
                        name=re.compile(pattern, re.IGNORECASE)).first,
                    self.page.get_by_text(
                        re.compile(pattern, re.IGNORECASE)).first):
                try:
                    if await locator.count() and await locator.is_visible():
                        await locator.click(timeout=timeout_ms)
                        return True
                except Exception:
                    continue
        return False

    async def select_first(self, selectors: list[str],
                           value: str) -> bool:
        """Choose a <select> option by value or label."""
        assert self.page is not None
        for selector in selectors:
            locator = self.page.locator(selector).first
            try:
                if await locator.count() and await locator.is_visible():
                    try:
                        await locator.select_option(value=value)
                    except Exception:
                        await locator.select_option(label=value)
                    return True
            except Exception:
                continue
        return False

    async def select_by_label(self, label: str, value: str,
                              exact: bool = True,
                              last: bool = False) -> bool:
        """Choose a native <select>/combobox option by its label
        (live guest shipping address: combobox 'State' of state
        codes, 2026-12-24)."""
        assert self.page is not None
        try:
            found = self.page.get_by_label(label, exact=exact)
            locator = found.last if last else found.first
            if await locator.count() and await locator.is_visible():
                try:
                    await locator.select_option(value=value)
                except Exception:
                    await locator.select_option(label=value)
                return True
        except Exception:
            pass
        return False

    async def click_nth_by_name(self, name: str, index: int,
                                timeout_ms: int = 5_000) -> bool:
        """Click the index-th visible button/link with this exact
        accessible name (checkout has three identical 'Change'
        buttons; caller verifies which section opened)."""
        assert self.page is not None
        seen = 0
        for role in ("button", "link"):
            locator = self.page.get_by_role(role, name=name, exact=True)
            try:
                count = await locator.count()
            except Exception:
                continue
            for i in range(count):
                item = locator.nth(i)
                try:
                    if not await item.is_visible():
                        continue
                except Exception:
                    continue
                if seen == index:
                    try:
                        await item.click(timeout=timeout_ms)
                        return True
                    except Exception:
                        return False
                seen += 1
        return False

    async def count_by_name(self, name: str) -> int:
        assert self.page is not None
        total = 0
        for role in ("button", "link"):
            try:
                total += await self.page.get_by_role(
                    role, name=name, exact=True).count()
            except Exception:
                pass
        return total

    async def press_escape(self) -> None:
        assert self.page is not None
        try:
            await self.page.keyboard.press("Escape")
        except Exception:
            pass

    async def fill_by_label(self, label: str, value: str,
                            exact: bool = False,
                            last: bool = False) -> bool:
        """Fill a textbox by its accessible label (live sign-in
        field: 'Phone number or email address', 2026-12-21).
        last=True targets the later of duplicate labels (billing
        address fields repeat shipping-address labels)."""
        assert self.page is not None
        try:
            found = self.page.get_by_label(label, exact=exact)
            locator = found.last if last else found.first
            if await locator.count() and await locator.is_visible():
                await locator.fill(value)
                return True
        except Exception:
            pass
        return False

    async def fill_js(self, keywords: list[str],
                      value: str) -> bool:
        """Last-resort fill by input attributes via JS.

        Guest checkout renders Contact info labels in page text
        while the inputs are not label-associated / not visible
        to Playwright (live 2026-12-26 task #7). Match inputs by
        type/autocomplete/name/id/placeholder/aria-label, prefer
        visible ones, set the value with the native setter so
        React sees it, and verify it stuck."""
        assert self.page is not None
        try:
            return bool(await self.page.evaluate(
                """([keywords, value]) => {
                  const inputs = [...document.querySelectorAll('input')];
                  const score = (el) => {
                    const hay = [el.type, el.autocomplete, el.name,
                      el.id, el.placeholder,
                      el.getAttribute('aria-label') || '']
                      .join(' ').toLowerCase();
                    return keywords.some(k => hay.includes(k));
                  };
                  const matches = inputs.filter(score);
                  if (!matches.length) return false;
                  const visible = matches.find(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  });
                  const el = visible || matches[0];
                  el.scrollIntoView({block: 'center'});
                  el.focus();
                  const setter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value').set;
                  setter.call(el, value);
                  el.dispatchEvent(new Event('input',
                    {bubbles: true}));
                  el.dispatchEvent(new Event('change',
                    {bubbles: true}));
                  el.blur();
                  return el.value === value;
                }""", [keywords, value]))
        except Exception:
            return False

    async def pick_store_js(self,
                            store_name: str | None = None) -> dict | None:
        """Pick a pickup store in an open store drawer.

        Product-page drawer (live HTML 2026-12-26): .sam-show
        blocks, .sam-store-name, button[data-store-id] 'Pick up
        here', availability text ('Available today' /
        'Order now, pick up on ...'). Checkout drawer uses
        similar rows with Select/Pick-up buttons and can mark a
        store 'Unavailable for pickup' — never pick those.
        Preference: named store, then 'Available today', then
        first selectable. Returns {name, store_id} or None."""
        assert self.page is not None
        try:
            return await self.page.evaluate(
                """(storeName) => {
                  const norm = s => (s || '').trim().toLowerCase();
                  const wanted = norm(storeName);
                  const candidates = [];
                  // Product-page SAM drawer.
                  document.querySelectorAll('.sam-show').forEach(
                    block => {
                      const btn = block.querySelector(
                        'button[data-store-id]');
                      if (!btn) return;
                      const nameEl = block.querySelector(
                        '.sam-store-name');
                      const text = norm(block.innerText);
                      candidates.push({
                        btn,
                        name: nameEl ? nameEl.innerText.trim() : '',
                        store_id: btn.getAttribute('data-store-id'),
                        unavailable: text.includes('unavailable'),
                        today: text.includes('available today'),
                      });
                    });
                  // Checkout drawer / generic rows.
                  if (!candidates.length) {
                    document.querySelectorAll('button').forEach(
                      btn => {
                        const label = norm(btn.innerText);
                        if (!['pick up here', 'select this store',
                              'make this my store', 'use this store',
                              'select'].includes(label)) return;
                        let row = btn;
                        for (let i = 0; i < 6 && row.parentElement;
                             i++) {
                          row = row.parentElement;
                          if (norm(row.innerText).length > 40) break;
                        }
                        const text = norm(row.innerText);
                        candidates.push({
                          btn, name: '', store_id: null,
                          unavailable: text.includes('unavailable'),
                          today: text.includes('available today')
                            || text.includes('ready today'),
                        });
                      });
                  }
                  const usable = candidates.filter(c => !c.unavailable);
                  if (!usable.length) return null;
                  let pick = wanted && usable.find(
                    c => norm(c.name).includes(wanted));
                  if (!pick) pick = usable.find(c => c.today);
                  if (!pick) pick = usable[0];
                  pick.btn.scrollIntoView({block: 'center'});
                  pick.btn.click();
                  return {name: pick.name,
                          store_id: pick.store_id};
                }""", store_name)
        except Exception:
            return None

    async def fill_first(self, selectors: list[str], value: str) -> bool:
        assert self.page is not None
        for selector in selectors:
            locator = self.page.locator(selector).first
            try:
                if await locator.count() and await locator.is_visible():
                    await locator.fill(value)
                    return True
            except Exception:
                continue
        return False
