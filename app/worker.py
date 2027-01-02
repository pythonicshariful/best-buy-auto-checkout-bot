"""Checkout worker: one task, one browser context, one sticky proxy.

Prototype status: the browser steps below run end-to-end against the
fixture site in tests/fixtures and are written to fail closed on the
live site — any step that cannot find its element, or that meets a
captcha/security check, parks the task as NEEDS_MANUAL with a
screenshot instead of guessing a click. Live Best Buy selectors still
need verification on the client's Mac with a real account.

Dry-run (the default) stops before payment. Payment states never
auto-retry.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from .address import Address, compare_addresses
from .browser_session import BrowserSession
from .captcha_solver import (CaptchaError, extract_captcha, inject_token,
                             solve_captcha)
from .config import Settings
from .crypto import SecretBox
from .db import Database
from .imap_service import ImapConfig, ImapService
from . import pcrichard_selectors as pc
from .monitor import QueueState, detect_queue_state
from .paypal_queue import PayPalQueue
from .proxy_manager import Proxy, ProxyManager
from .selectors import (
    ADD_TO_CART_NAMES, CHECKOUT_NAMES, CONFIRM_NAMES, CONTINUE_NAMES,
    CSS_FALLBACKS, GUEST_CONTACT_LABELS, GUEST_FIELD_CSS,
    GUEST_FIELD_LABELS, GUEST_NAMES, GUEST_VALIDATION_ALERTS,
    KEEP_ADDRESS_NAMES, PAYPAL_NAMES, PICKUP_PERSON_DIALOG,
    PICKUP_PERSON_LABELS, STORE_SEARCH_NAMES,
    STORE_SELECT_NAMES, STORE_ZIP_LABELS, SWITCH_TO_PICKUP_NAMES,
    SWITCH_TO_SHIPPING_NAMES, PageKind, fulfillment_available,
    fulfillment_names, guest_option_available, parse_order_number,
    parse_price, parse_sku, shipping_speed_names,
)
from .session_vault import SessionVault
from .state_machine import TaskState
from .tab_pool import TabPool


class NeedsManual(Exception):
    """Park the task for a human (captcha, security check, unknown page)."""


class GuardrailStop(Exception):
    """Price/quantity/SKU guardrail failed; abort before payment."""


class TwoFaRequired(Exception):
    pass


@dataclass
class CartSnapshot:
    sku: str | None
    quantity: int
    total: float | None


def verify_cart(cart: CartSnapshot, expected_sku: str | None,
                expected_quantity: int, max_price: float | None) -> None:
    if expected_sku and cart.sku and cart.sku != expected_sku:
        raise GuardrailStop(f"SKU mismatch: cart {cart.sku} != {expected_sku}")
    if cart.quantity != expected_quantity:
        raise GuardrailStop(f"quantity {cart.quantity} != {expected_quantity}")
    if max_price is not None:
        if cart.total is None:
            raise GuardrailStop("cart total unreadable; refusing to pay")
        if cart.total > max_price:
            raise GuardrailStop(f"total {cart.total} over max price {max_price}")


def is_guest_task(task: dict) -> bool:
    return (task.get("checkout_mode") or "account") == "guest"


def task_site(task: dict) -> str:
    """Store for this task; old tasks (pre-site column) are
    Best Buy, which stays the default everywhere."""
    return (task.get("site") or "bestbuy").strip().lower()


# Guest profile pool: one lock per reusable on-disk profile slot,
# keyed by (profiles dir, slot). Guest checkout used to run in a
# fresh ephemeral context every task; Best Buy stalls product-page
# navigation for brand-new profiles (live 2026-12-26: homepage
# warm-up ok, product goto timed out 20s on all 3 retries), while
# aged profiles carrying bot-protection cookies load. The pool
# keeps a few guest profiles alive across tasks; a slot is held
# for the whole task so two Chromes never share one profile dir.
_GUEST_PROFILE_LOCKS: dict[tuple[str, int], asyncio.Lock] = {}
_ACCOUNT_PROFILE_LOCKS: dict[int, asyncio.Lock] = {}


def _guest_profile_lock(base: Path, slot: int) -> asyncio.Lock:
    key = (str(base), slot)
    lock = _GUEST_PROFILE_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _GUEST_PROFILE_LOCKS[key] = lock
    return lock


class CheckoutWorker:
    def __init__(self, db: Database, settings: Settings | None = None,
                 box: SecretBox | None = None,
                 proxy_manager: ProxyManager | None = None,
                 imap_service: ImapService | None = None,
                 paypal_queue: PayPalQueue | None = None,
                 tab_pool: TabPool | None = None):
        self.db = db
        self.settings = settings or Settings.from_env()
        self.box = box
        self.proxy_manager = proxy_manager or ProxyManager()
        self.imap_service = imap_service or ImapService()
        self.paypal_queue = paypal_queue or PayPalQueue(
            parallelism=self.settings.payment_parallelism)
        # Batch tab mode: session comes from the shared tab pool
        # (isolated context per account). None = single-task path
        # (persistent profile / CDP attach), unchanged.
        self.tab_pool = tab_pool
        self.session: BrowserSession | None = None
        self._guest_lock: asyncio.Lock | None = None
        self._account_lock: asyncio.Lock | None = None
        self._proxy: Proxy | None = None
        self._task_started_at = datetime.now(timezone.utc)

    # -- setup steps ----------------------------------------------------
    async def assign_proxy(self, task: dict) -> None:
        self._load_proxies_from_db()
        self._proxy = self.proxy_manager.acquire(task["id"])
        if self._proxy is None and self.settings.require_proxy:
            raise GuardrailStop("no proxy available and BOT_REQUIRE_PROXY is on")
        if self._proxy:
            self.db.log_event(task["id"], TaskState.PROXY_ASSIGNED,
                              f"proxy {self._proxy.masked()}")
        else:
            self.db.log_event(task["id"], TaskState.PROXY_ASSIGNED,
                              "no proxy configured; running on local IP")

    def _load_proxies_from_db(self) -> None:
        for row in self.db.list_proxies():
            password = None
            if row.get("password_enc"):
                pass  # list_proxies never exposes it; loaded below by id
            full = self.db.conn.execute(
                "SELECT * FROM proxies WHERE id=?", (row["id"],)).fetchone()
            if full["password_enc"] and self.box:
                password = self.box.decrypt(full["password_enc"])
            self.proxy_manager.add(Proxy(
                host=full["host"], port=full["port"],
                username=full["username"], password=password))

    async def _acquire_guest_profile(
            self, task: dict) -> tuple[Path, int] | None:
        """Take a free reusable guest profile slot, waiting if all
        are busy. Returns (profile dir, slot), or None when the
        pool is disabled."""
        count = int(getattr(self.settings, "guest_profiles", 4) or 0)
        if count <= 0:
            return None
        base = self.settings.db_path.parent / "profiles"
        for slot in range(1, count + 1):
            lock = _guest_profile_lock(base, slot)
            if not lock.locked():
                await lock.acquire()
                self._guest_lock = lock
                return base / f"guest-{slot}", slot
        self.db.log_event(
            task["id"], None,
            f"all {count} guest profiles busy; waiting for one")
        lock = _guest_profile_lock(base, 1)
        await lock.acquire()
        self._guest_lock = lock
        return base / "guest-1", 1

    def _release_guest_profile(self) -> None:
        if self._guest_lock is not None:
            if self._guest_lock.locked():
                self._guest_lock.release()
            self._guest_lock = None

    async def _goto_product(self, task: dict, product: dict) -> None:
        """Navigate to the product page with recovery.

        Direct goto stalls intermittently even after a good
        homepage warm-up (live 2026-12-26: 20s commit timeout on
        every retry). Recovery ladder, each step logged:
        direct -> homepage reload + direct -> homepage search
        click-through -> direct with a longer timeout.
        Fixture (file:) URLs keep the plain single goto."""
        assert self.session is not None
        url = product["url"]
        if task_site(task) == "pcrichard":
            await self._pc_goto_product(task, product)
            return
        if not url.startswith("http"):
            await self.session.goto(url)
            return
        last_exc: Exception | None = None
        plan = ["direct", "home+direct", "search", "direct-long"]
        for attempt, method in enumerate(plan, start=1):
            try:
                if method == "direct":
                    await self.session.goto(url, attempts=1)
                elif method == "home+direct":
                    await self.session.goto(
                        "https://www.bestbuy.com/", attempts=1)
                    await asyncio.sleep(3)
                    await self.session.goto(url, attempts=1)
                elif method == "search":
                    if not await self._search_click_through(
                            task, product):
                        # Ordinary ladder failure, not terminal:
                        # the long-timeout attempt still runs.
                        raise TimeoutError(
                            "search click-through found no "
                            "product link")
                else:  # direct-long
                    await self.session.goto(
                        url, attempts=1, timeout_ms=45_000)
                self.db.log_event(
                    task["id"], None,
                    f"product page loaded attempt {attempt} "
                    f"via {method} url={self.session.page.url}")
                return
            except NeedsManual:
                raise
            except Exception as exc:
                last_exc = exc
                self.db.log_event(
                    task["id"], None,
                    f"product nav attempt {attempt} ({method}) "
                    f"failed: {type(exc).__name__}: "
                    f"{str(exc)[:160]}")
                await asyncio.sleep(2)
        raise NeedsManual(
            "product page would not load after direct, homepage "
            "reload, search click-through and long-timeout "
            f"attempts; last error: {last_exc}")

    async def _search_click_through(self, task: dict,
                                    product: dict) -> bool:
        """Homepage -> search the SKU -> click the product result.
        Click-through navigation is treated differently by the
        edge than a cold direct goto."""
        assert self.session is not None and self.session.page
        sku = str(product.get("sku") or "").strip()
        if not sku:
            return False
        page = self.session.page
        await self.session.goto("https://www.bestbuy.com/",
                                attempts=1)
        await asyncio.sleep(2)
        # Header search can be collapsed behind a trigger.
        await self.session.click_by_names(
            [r"^search$"], timeout_ms=2_000)
        filled = False
        for selector in ("#gh-search-input",
                         "input[type='search']",
                         "input[placeholder*='Search' i]",
                         "[data-testid='search-input']"):
            try:
                loc = page.locator(selector).first
                if await loc.count() and await loc.is_visible():
                    await loc.click(timeout=3_000)
                    await loc.fill(sku)
                    filled = True
                    break
            except Exception:
                continue
        if not filled:
            self.db.log_event(task["id"], None,
                              "search click-through: no search box")
            return False
        await page.keyboard.press("Enter")
        await asyncio.sleep(4)
        for selector in (f"a[href*='/{sku}.p']",
                         f"a[href*='{sku}']"):
            try:
                loc = page.locator(selector).first
                if await loc.count() and await loc.is_visible():
                    await loc.click(timeout=10_000)
                    try:
                        await page.wait_for_load_state(
                            "domcontentloaded", timeout=15_000)
                    except Exception:
                        pass
                    await asyncio.sleep(2)
                    return sku in page.url or sku in (
                        await self.session.page_text())
            except Exception:
                continue
        self.db.log_event(
            task["id"], None,
            f"search click-through: no result link for SKU {sku} "
            f"url={page.url}")
        return False

    async def restore_session(self, task: dict) -> None:
        storage_state = None
        if self.box and task.get("account_id"):
            storage_state = SessionVault(self.db, self.box).load(task["account_id"])
        if self.tab_pool is not None:
            self.session = await self.tab_pool.open_session(
                proxy=self._proxy.playwright_dict() if self._proxy else None,
                storage_state=storage_state,
                default_timeout_ms=self.settings.step_timeout_seconds * 1000)
            self.db.log_event(
                task["id"], None,
                f"tab mode: isolated tab "
                f"({self.tab_pool.open_tabs}/{self.tab_pool.max_tabs} "
                "tabs open); account cookies + per-tab proxy applied")
        elif is_guest_task(task):
            # Guest: never an account profile (that may be signed
            # in, turning this into account checkout). A dedicated
            # reusable guest profile instead, which never signs
            # in. Headed (the default): launch that profile as a
            # plain OS Chrome process and attach over CDP, exactly
            # like account profiles — bot-launched Chrome stalls
            # on Best Buy product pages even headed with an aged
            # profile (live 2026-12-26, tasks #5/#6), while the
            # hand-launched profile loads them. Headless servers
            # (BOT_HEADLESS=1) keep the launched persistent
            # context. The guest Chrome stays open between tasks.
            acquired = await self._acquire_guest_profile(task)
            guest_dir, slot = acquired if acquired else (None, 0)
            cdp_url = None
            if guest_dir and not self.settings.headless:
                try:
                    from .chrome_launch import launch_chrome
                    proxy = None
                    if self._proxy:
                        proxy = {
                            "host": self._proxy.host,
                            "port": self._proxy.port,
                            "username": self._proxy.username,
                            "password": self._proxy.password,
                            "scheme": self._proxy.scheme}
                    result = launch_chrome(
                        guest_dir, port=9330 + slot, proxy=proxy)
                    cdp_url = result["cdp_url"]
                    self.db.log_event(
                        task["id"], None,
                        f"guest checkout: hand-launched guest "
                        f"Chrome profile {guest_dir} "
                        f"port {9330 + slot} attach")
                except Exception as exc:
                    self.db.log_event(
                        task["id"], None,
                        f"guest Chrome launch failed ({exc}); "
                        "falling back to launched profile")
            self.session = BrowserSession(
                headless=self.settings.headless,
                proxy=(self._proxy.playwright_dict()
                       if self._proxy and not cdp_url else None),
                default_timeout_ms=self.settings.step_timeout_seconds * 1000,
                channel=self.settings.browser_channel,
                user_data_dir=(str(guest_dir)
                               if guest_dir and not cdp_url
                               else None),
                cdp_url=cdp_url)
            if not cdp_url:
                self.db.log_event(
                    task["id"], None,
                    f"guest checkout: reusable guest profile "
                    f"{guest_dir}" if guest_dir else
                    "guest checkout: ephemeral browser context "
                    "(BOT_GUEST_PROFILES=0)")
        else:
            # One Chrome profile per account, always
            # (operator 2026-12-23): auto-create + launch
            # the account's own profile, attach to it.
            # Cookies are NEVER cleared between runs.
            # Same account never runs twice at once: two tasks
            # would share one Chrome/profile (final multi-
            # profile check 2026-12-27).
            lock = _ACCOUNT_PROFILE_LOCKS.setdefault(
                int(task["account_id"]), asyncio.Lock())
            if lock.locked():
                self.db.log_event(
                    task["id"], None,
                    "account profile busy; waiting for the "
                    "running task on this account")
            await lock.acquire()
            self._account_lock = lock
            cdp_url = self.settings.cdp_url
            try:
                from .chrome_launch import launch_chrome
                profile = self.db.chrome_profile_for_account(
                    task["account_id"])
                if profile is None:
                    # Claim an existing unbound profile
                    # (operator's 9222) for this account.
                    for cand in self.db.list_chrome_profiles():
                        if not cand.get("account_id"):
                            self.db.update_chrome_profile(
                                cand["id"],
                                account_id=task["account_id"])
                            profile = self.db.get_chrome_profile(
                                cand["id"], internal=True)
                            break
                if profile is None:
                    account = self._account(task)
                    created = self.db.add_chrome_profile(
                        name=account["email"],
                        account_id=task["account_id"])
                    profile = self.db.get_chrome_profile(
                        created["id"], internal=True)
                folder = (self.settings.db_path.parent
                          / "chrome-profiles"
                          / f"profile-{profile['id']}")
                result = launch_chrome(folder,
                                       port=profile["port"])
                cdp_url = result["cdp_url"]
                self.db.log_event(
                    task["id"], None,
                    f"account profile '{profile['name']}' "
                    f"port {profile['port']}")
            except Exception as exc:
                self.db.log_event(
                    task["id"], None,
                    f"account profile launch failed: {exc}")
            self._cdp_url = cdp_url
            self.session = BrowserSession(
                headless=self.settings.headless,
                proxy=self._proxy.playwright_dict() if self._proxy else None,
                storage_state=storage_state,
                default_timeout_ms=self.settings.step_timeout_seconds * 1000,
                channel=self.settings.browser_channel,
                user_data_dir=str(
                    self.settings.db_path.parent / "profiles"
                    / f"account-{task['account_id']}"),
                cdp_url=cdp_url,
            )
        if self.tab_pool is None and self.settings.cdp_url:
            self.db.log_event(
                task["id"], None,
                "attached to hand-launched Chrome via CDP "
                f"({self.settings.cdp_url}); using that profile's "
                "own sign-in, proxy/session-vault not applied")
        await self.session.start()
        if is_guest_task(task) and self.db.get_setting(
                "guest_clear_cookies") == "1":
            # Operator-requested fresh-cookie test (2026-12-27):
            # clear guest profile cookies once, then consume flag.
            self.db.set_setting("guest_clear_cookies", "0")
            await self.session.clear_cookies()
            self.db.log_event(
                task["id"], None,
                "guest cookies cleared before test "
                "(operator request)")
        product = self._product(task)
        if product["url"].startswith("http"):
            # Warm up on the home page first: landing directly on a
            # product URL with a fresh profile is what the edge stalls
            # (live 2026-12-17). A failed warm-up is not fatal.
            home_url = (pc.HOME_URL if task_site(task) == "pcrichard"
                        else "https://www.bestbuy.com/")
            try:
                await self.session.goto(home_url)
                # Fresh cookies -> country chooser; pick US first.
                await self.session.dismiss_popups()
                # Give bot-protection scripts time to run and set
                # their cookies, with a little human-like movement.
                page = self.session.page
                if page is not None:
                    await page.mouse.move(300, 250)
                    await asyncio.sleep(1)
                    await page.mouse.move(700, 420, steps=12)
                    await page.mouse.wheel(0, 600)
                await asyncio.sleep(4)
                title = await page.title() if page else "?"
                text = await self.session.page_text()
                self.db.log_event(
                    task["id"], None,
                    f"homepage warm-up ok title={title!r} "
                    f"text={text[:200]!r}")
            except Exception as exc:
                self.db.log_event(task["id"], None,
                                  f"homepage warm-up failed: {exc}")
            # Guest profiles are reused and must stay signed out:
            # a "Hi," greeting would turn this into account
            # checkout. It should never happen (guest flow never
            # signs in); if it does, drop cookies and re-warm.
            if is_guest_task(task):
                try:
                    page_now = await self.session.page_text()
                    signed_in = (
                        any(m in page_now.lower()
                            for m in pc.SIGNED_IN_MARKERS)
                        if task_site(task) == "pcrichard"
                        else "Hi," in page_now)
                    if signed_in:
                        self.db.log_event(
                            task["id"], None,
                            "guest profile was signed in; clearing "
                            "cookies to stay guest")
                        await self.session.clear_cookies()
                        await self.session.goto(home_url, attempts=1)
                        await asyncio.sleep(3)
                except Exception as exc:
                    self.db.log_event(
                        task["id"], None,
                        f"guest signed-in check failed: {exc}")
            # Homepage warm-up, then the product page via the
            # recovery ladder in _goto_product. Login comes from
            # the dashboard-imported cookies in the vault, which
            # BrowserSession applies to the profile at start.
        # Account profile: make sure it is signed in before the
        # product page, using the homepage Account -> Sign In
        # flow ported from the earlier Best Buy bot where login
        # was proven live (2026-12-26). Direct /identity/signin
        # gives "Sorry, something went wrong" and never logs in.
        # A failed login parks the task instead of silently
        # continuing signed out.
        if product["url"].startswith("http") and not is_guest_task(task):
            if task_site(task) == "pcrichard":
                await self._pc_ensure_logged_in(task)
            else:
                await self._ensure_logged_in(task)
        await self._goto_product(task, product)
        await self._fail_if_manual(task)

    async def _ensure_logged_in(self, task: dict) -> bool:
        """Homepage Account -> Sign In login (ported 2026-12-26).

        Already signed in ("Hi, <name>" header, which can load
        late) -> straight through. Signed out -> human-click
        #account-menu-account-button, then
        [data-testid=signInButton], retrying past header-load
        misses and the "something went wrong" page, then
        login_check (email -> Continue -> password/OTP), then
        skip the optional Add Recovery Phone page. Login is
        only confirmed by the Hi greeting or that recovery page;
        anything else parks as NEEDS_MANUAL before the product.
        """
        assert self.session is not None and self.session.page
        for _ in range(6):
            text = await self.session.page_text()
            if "Hi," in text:
                self.db.log_event(
                    task["id"], None,
                    "already signed in (Hi greeting); "
                    "skipping login")
                return True
            await asyncio.sleep(3)
        self.db.log_event(
            task["id"], None,
            "profile signed out; logging in as task account")
        for attempt in range(1, 11):
            if attempt > 1:
                await self.session.goto(
                    "https://www.bestbuy.com/", attempts=1)
                await asyncio.sleep(5)
                if "Hi," in await self.session.page_text():
                    return True
            await self.session.dismiss_popups()
            c1 = (await self.session.human_click_css(
                      "#account-menu-account-button")
                  or await self.session.human_click_by_name(
                      "Account Sign in"))
            self.db.log_event(
                task["id"], None,
                f"login attempt {attempt}: account click={c1} "
                f"url={self.session.page.url}")
            await asyncio.sleep(5)  # menu opens slowly
            if "Hi," in await self.session.page_text():
                return True
            c2 = (await self.session.human_click_css(
                      "[data-testid=signInButton]")
                  or await self.session.human_click_by_name(
                      "Sign In"))
            self.db.log_event(
                task["id"], None,
                f"login attempt {attempt}: sign in click={c2} "
                f"url={self.session.page.url} "
                f"kind={await self.session.kind()}")
            await asyncio.sleep(2)
            text = (await self.session.page_text()).lower()
            if "something went wrong" in text:
                await self.session.click_by_names(
                    [r"go back.*try again"], timeout_ms=5_000)
                await asyncio.sleep(3)
                continue
            if c2:
                break
        await self.login_check(task)
        # Optional Add Recovery Phone page = login succeeded;
        # skip it and keep the session (live 2026-12-26).
        await self.session.human_click_css(
            "button[data-track='Add Recovery Phone - "
            "Skip for now']")
        await asyncio.sleep(2)
        text = await self.session.page_text()
        if "Hi," in text or "recovery phone" in text.lower():
            self.db.log_event(task["id"], None,
                              "login confirmed")
            return True
        self.db.log_event(
            task["id"], None,
            "login not confirmed; stopping before product")
        raise NeedsManual("login not confirmed")

    async def login_check(self, task: dict) -> bool:
        """Email + password login, OTP via IMAP if asked.

        Cookies are first choice; when Best Buy still asks
        sign-in (checkout step-up, live 2026-12-21: email
        prefilled + Continue), fall back to the account's
        stored email/password, and if a code page follows,
        read the OTP from the account mailbox over IMAP.
        """
        assert self.session is not None
        if is_guest_task(task):
            return True  # guest never signs in
        if task_site(task) == "pcrichard":
            # P.C. Richard sign-in runs in restore_session and at
            # checkout; here only handle a sign-in wall in front
            # of us right now.
            if await self.session.kind() is PageKind.SIGNIN:
                await self._pc_fill_email_password(task)
            return True
        kind = await self.session.kind()
        if kind is not PageKind.SIGNIN:
            return True
        account = self._account(task)
        password = None
        if account.get("password_enc") and self.box:
            password = self.box.decrypt(account["password_enc"])
        # Step 1: email (may be prefilled) + Continue.
        filled = await self.session.fill_by_label(
            "Phone number or email address", account["email"])
        if not filled:
            await self.session.fill_first(
                CSS_FALLBACKS["email"], account["email"])
        # Live Continue selector (2026-12-22):
        # button.cia-form__controls__submit. Human click first:
        # programmatic clicks are ignored here (live 2026-12-26).
        clicked = (await self.session.human_click_css(
                       "button.cia-form__controls__submit")
                   or await self.session.click_css(
                       ["button.cia-form__controls__submit",
                        "button[data-track='Sign In: Continue']"]))
        if not clicked:
            await self.session.click_by_names(
                [r"^continue$", r"continue"], timeout_ms=3_000)
        await asyncio.sleep(2)
        await self._fail_if_manual(task)
        self.db.log_event(task["id"], TaskState.LOGIN_CHECK,
                          f"login step1 kind={await self.session.kind()} "
                          f"url={self.session.page.url} "
                          f"text={(await self.session.page_text())[:300]!r}")
        # Step 2: password page, or OTP page, or done.
        for _ in range(3):
            kind = await self.session.kind()
            if kind is PageKind.TWO_FA:
                await self.handle_2fa(task)
                continue
            if kind is not PageKind.SIGNIN:
                return True
            if not password:
                raise NeedsManual(
                    "sign-in required but no stored password "
                    "for this account")
            filled = await self.session.fill_first(
                CSS_FALLBACKS["password"], password)
            if not filled:
                # "Choose a sign-in method" page (live
                # 2026-12-21): radios Text a code (default),
                # Send a code to my email, Email a sign-in
                # link, Use your Google account, Use
                # password. Prefer email code when IMAP is
                # configured, else password; never text.
                chose = False
                self._code_requested_at = datetime.now(timezone.utc)
                if self._imap_config(task) is not None:
                    chose = await self.session.click_radio(
                        "Send a code to my email")
                if not chose:
                    chose = await self.session.click_radio(
                        "Use password")
                if chose:
                    (await self.session.human_click_css(
                         "button.cia-form__controls__submit")
                     or await self.session.click_by_names(
                         [r"^continue$"], timeout_ms=3_000))
                    await asyncio.sleep(2)
                    self.db.log_event(
                        task["id"], TaskState.LOGIN_CHECK,
                        f"login method chosen kind="
                        f"{await self.session.kind()} "
                        f"text={(await self.session.page_text())[:300]!r}")
                    continue
                raise NeedsManual("sign-in form not recognised")
            clicked = await self.session.click_by_names(
                ["Sign In", r"sign in", r"log in", r"^continue$"])
            if not clicked:
                raise NeedsManual("sign-in button not found")
            await asyncio.sleep(2.5)
            await self._fail_if_manual(task)
            self.db.log_event(
                task["id"], TaskState.LOGIN_CHECK,
                f"login password submitted kind="
                f"{await self.session.kind()} "
                f"text={(await self.session.page_text())[:300]!r}")
        if await self.session.kind() is PageKind.SIGNIN:
            if self.box:
                SessionVault(self.db, self.box).mark_expired(
                    task["account_id"])
            raise NeedsManual(
                "still on sign-in page after login attempt")
        return True

    async def wait_queue(self, task: dict) -> None:
        """Hold the queue session until admitted or timeout."""
        assert self.session is not None
        deadline = asyncio.get_event_loop().time() + self.settings.queue_timeout_seconds
        while asyncio.get_event_loop().time() < deadline:
            kind = await self.session.kind()
            if kind is PageKind.MANUAL:
                await self._fail_if_manual(task)
                continue
            # Greyed-button queue pages can still contain "add to
            # cart" text and read as PRODUCT; queue wording wins.
            state = detect_queue_state(await self.session.page_text(),
                                       self.session.page.url
                                       if self.session.page else "")
            if state is QueueState.WAITING:
                await asyncio.sleep(5)
                continue
            if state is QueueState.SOLD_OUT:
                raise NeedsManual("queue ended: item sold out")
            if state is QueueState.VERIFY or kind is PageKind.TWO_FA:
                await self.handle_2fa(task)
                return
            if kind in (PageKind.PRODUCT, PageKind.CART, PageKind.CHECKOUT,
                        PageKind.SIGNIN):
                return
            await asyncio.sleep(5)
        raise NeedsManual("queue timeout")

    async def add_to_cart(self, task: dict) -> CartSnapshot:
        assert self.session is not None and self.session.page is not None
        if task_site(task) == "pcrichard":
            return await self._pc_add_to_cart(task)
        product = self._product(task)
        # Clear leftover cart items first (live 2026-12-22:
        # badge grew to 4, total over max price).
        if not product["url"].startswith("file:"):
            try:
                await self.session.goto(
                    urljoin(product["url"], "/cart"))
                await asyncio.sleep(2)
                for _ in range(10):
                    removed = await self.session.click_by_names(
                        [r"^remove$", r"remove item"])
                    if not removed:
                        break
                    await asyncio.sleep(1.5)
                self.db.log_event(task["id"], None,
                                  "cart cleared before add")
            except Exception as exc:
                self.db.log_event(task["id"], None,
                                  f"cart clear skipped: {exc}")
            # Back to the product page through the same recovery
            # ladder; a stall here must not be swallowed as a
            # skipped cart-clear (live 2026-12-26).
            await self._goto_product(task, product)
            await asyncio.sleep(2)
        # Cart-empty retry (operator 2026-12-27): if the cart
        # page says 'Your cart is empty.', go back to the
        # product page and try adding again (3 cycles).
        for cycle in range(3):
            kind = await self.session.kind()
            if kind is PageKind.QUEUE:
                await self.wait_queue(task)
                kind = await self.session.kind()
            if kind is PageKind.SIGNIN:
                await self.login_check(task)
            # SKU-exact PDP button first (live-verified testid from the
            # Tampermonkey bot); never a carousel/upsell button.
            sku = str(product.get("sku") or "")
            # Live 2026-12-22: click reported success but item
            # never reached cart (SanDisk + PNY). Verify after
            # each attempt: confirmation text or cart count.
            async def _added() -> bool:
                text = (await self.session.page_text()).lower()
                return ("added to cart" in text
                        or "item added" in text
                        or "go to cart" in text
                        or "view cart" in text
                    or "in cart" in text)
            clicked = False
            for attempt in range(3):
                if attempt == 0 and sku:
                    clicked = await self.session.click_css(
                        [f"button[data-testid='pdp-add-to-cart-{sku}']"])
                elif attempt == 1:
                    clicked = await self.session.click_by_names(
                        ADD_TO_CART_NAMES)
                else:
                    # JS click fallback on the SKU button.
                    try:
                        clicked = bool(await self.session.page.evaluate(
                            """(sku) => { const b = document.querySelector(
                            `button[data-testid="pdp-add-to-cart-${sku}"]`);
                            if (!b) return false;
                            b.scrollIntoView(); b.click(); return true; }""",
                            sku))
                    except Exception:
                        clicked = False
                self.db.log_event(
                    task["id"], None,
                    f"add-to-cart attempt {attempt + 1} clicked={clicked}")
                await asyncio.sleep(4)
                if await _added():
                    break
                if clicked:
                    # Landed click, no confirmation text: still
                    # usually an add (live 2026-12-27: three
                    # clicked attempts made Qty 2). Cart verify
                    # judges; do not click again.
                    break
                if await self.session.kind() is PageKind.QUEUE:
                    break
            # Button disappearing after a click usually means
            # the add worked (live 2026-12-22): proceed to the
            # cart check, which is the real judge.
            self.db.log_event(
                task["id"], None,
                f"after add attempts url={self.session.page.url} "
                f"text={(await self.session.page_text())[:400]!r}")
            await self._fail_if_manual(task)
            if await self.session.kind() is PageKind.QUEUE:
                await self.wait_queue(task)
            # Read the cart itself, not the product page: SKU/qty/total
            # guardrails must judge what would actually be paid for.
            cart_url = urljoin(product["url"], "cart.html") \
                if product["url"].startswith("file:") else \
                urljoin(product["url"], "/cart")
            if "cart" not in self.session.page.url:
                await self.session.goto(cart_url)
            # Cart total sometimes renders late (live 2026-12-22:
            # total=None once, $22.85 before): re-read a few
            # times, reloading once, before refusing to pay.
            text = ""
            for attempt in range(4):
                await asyncio.sleep(2)
                text = await self.session.page_text()
                if parse_price(text):
                    break
                if attempt == 1:
                    await self.session.goto(cart_url)
            self.db.log_event(task["id"], None,
                              f"cart page url={self.session.page.url} "
                              f"text={text[:300]!r}")
            qty_match = re.search(r"qty[:\s]*(\d+)", text, re.I)
            snapshot = CartSnapshot(
                sku=parse_sku(text, self.session.page.url) or product.get("sku"),
                # Real cart quantity, not the requested one:
                # double-adds made Qty 2 live 2026-12-27 and
                # the guard must see it.
                quantity=(int(qty_match.group(1)) if qty_match
                          else product.get("quantity", 1)),
                total=parse_price(text),
            )
            if "your cart is empty" not in text.lower():
                return snapshot
            self.db.log_event(
                task["id"], None,
                f"cart empty after add (cycle {cycle + 1}/3); "
                "returning to product page to retry")
            if cycle < 2:
                await self.session.dismiss_popups()
                await self._goto_product(task, product)
                await asyncio.sleep(2)
        return snapshot

    async def checkout_and_address(self, task: dict) -> None:
        assert self.session is not None
        if task_site(task) == "pcrichard":
            await self._pc_checkout(task)
            return
        if is_guest_task(task):
            await self._guest_checkout(task)
            return
        clicked = await self.session.click_by_names(CHECKOUT_NAMES)
        if not clicked:
            clicked = await self.session.click_css(CSS_FALLBACKS["checkout"])
        if not clicked and await self.session.kind() is not PageKind.CHECKOUT:
            raise NeedsManual("Checkout button not found")
        # Sign-in redirect can take a few seconds (live
        # 2026-12-22 probe missed it with a 1.5s wait).
        for _ in range(6):
            await asyncio.sleep(1.5)
            if await self.session.kind() in (
                    PageKind.SIGNIN, PageKind.CHECKOUT,
                    PageKind.TWO_FA, PageKind.ADDRESS_VERIFY):
                break
        await self._fail_if_manual(task)
        if await self.session.kind() is PageKind.SIGNIN:
            # Checkout sign-in step-up: email+password, OTP
            # via IMAP if asked, then back to checkout.
            await self.login_check(task)
            await asyncio.sleep(1.5)
        if await self.session.kind() is PageKind.TWO_FA:
            raise TwoFaRequired()
        # Address verification dialog: always keep the entered
        # (jigged) address, never the suggested standardised one.
        for _ in range(3):
            if await self.session.kind() is not PageKind.ADDRESS_VERIFY:
                break
            clicked_keep = await self.session.click_by_names(
                KEEP_ADDRESS_NAMES, timeout_ms=3_000)
            if not clicked_keep:
                raise NeedsManual(
                    "address verification dialog without "
                    "'use address as entered' option")
            await asyncio.sleep(1.5)
        await self.session.click_by_names(KEEP_ADDRESS_NAMES, timeout_ms=3_000)
        address = self._address(task)
        if address is not None:
            verdict = compare_addresses(address, await self.session.page_text())
            self.db.log_event(task["id"], TaskState.ADDRESS,
                              f"address compare: {verdict}")
            if verdict == "major":
                raise GuardrailStop("checkout address differs from entered address")
        await self.select_fulfillment(task, required=True)
        if task.get("fulfillment") == "delivery":
            await self._select_shipping_speed(task)

    # -- fulfillment (pickup / delivery) ------------------------------
    # Live-captured patterns where noted in app/selectors.py;
    # billing-input/store-row selectors are UNVERIFIED.
    # failure here parks NEEDS_MANUAL with a clear log, never guesses.
    async def select_fulfillment(self, task: dict,
                                 required: bool) -> bool:
        assert self.session is not None
        if task_site(task) == "pcrichard":
            # P.C. Richard fulfillment is chosen on the product
            # page (best effort) and again, required, at checkout
            # in _pc_checkout; Best Buy switch-button logic must
            # never click around on a P.C. Richard page.
            return True
        fulfillment = task.get("fulfillment")
        if not fulfillment:
            return True
        if getattr(self, "_fulfillment_selected", None) == fulfillment \
                and not required:
            return True
        names = fulfillment_names(fulfillment)
        # Checkout shows a switch button for the OTHER option
        # (live-captured both ways): 'Switch to shipping' means
        # pickup is already selected, 'Switch to pickup' means
        # shipping is. Never click the switch away from the
        # requested fulfillment.
        page_now = (await self.session.page_text()).lower()
        already = (
            (fulfillment == "pickup"
             and "switch to shipping" in page_now)
            or (fulfillment == "delivery"
                and "switch to pickup" in page_now))
        if already:
            clicked = True
            self.db.log_event(
                task["id"], None,
                f"fulfillment already selected: {fulfillment}")
        else:
            switch = (SWITCH_TO_SHIPPING_NAMES
                      if fulfillment == "delivery"
                      else SWITCH_TO_PICKUP_NAMES)
            clicked = await self.session.click_by_names(switch)
            if not clicked:
                clicked = await self.session.click_label_patterns(names)
            if not clicked:
                clicked = await self.session.click_by_names(names)
        text = await self.session.page_text()
        if clicked:
            await asyncio.sleep(1.5)
            self._fulfillment_selected = fulfillment
            self.db.log_event(task["id"], None,
                              f"fulfillment selected: {fulfillment}")
        elif fulfillment_available(text, fulfillment):
            # Option is on the page but not clickable by our
            # patterns (may already be the selected default).
            self.db.log_event(
                task["id"], None,
                f"fulfillment {fulfillment} shown but no clickable "
                "option matched; assuming page default")
            if required and fulfillment == "pickup" and not (
                    task.get("pickup_zip") or task.get("pickup_store")):
                pass  # store already chosen on page is acceptable
            self._fulfillment_selected = fulfillment
        elif required:
            raise NeedsManual(
                f"{fulfillment} option not found on checkout page "
                "(selector not live-verified); human needed")
        else:
            self.db.log_event(
                task["id"], None,
                f"fulfillment {fulfillment} not offered on this "
                "page yet; will retry at checkout")
            return False
        if fulfillment == "pickup":
            # Live pickup details: radio 'In-Store' exact.
            await self.session.click_label_patterns([r"^in-store$"])
            await self._select_pickup_store(task, required=required)
        return True

    async def _select_shipping_speed(self, task: dict) -> None:
        """Shipping details speed radio (live-captured):
        /^Standard Shipping/ or /^Express Shipping/. Standard is
        the page default, so a missing standard radio is logged,
        not fatal; a requested express radio that is absent parks
        NEEDS_MANUAL instead of silently shipping standard."""
        assert self.session is not None
        speed = task.get("shipping_speed") or "standard"
        names = shipping_speed_names(speed)
        clicked = await self.session.click_label_patterns(names)
        if not clicked:
            clicked = await self.session.click_by_names(names)
        if clicked:
            await asyncio.sleep(1)
            self.db.log_event(task["id"], None,
                              f"shipping speed selected: {speed}")
        elif speed == "express":
            raise NeedsManual(
                "Express Shipping option not found on Shipping "
                "details section; human needed")
        else:
            self.db.log_event(
                task["id"], None,
                "Standard Shipping radio not shown; assuming "
                "page default")

    async def _click_change_until(self, markers: list[str]) -> bool:
        """Checkout has three identical 'Change' buttons (pickup
        location / pickup person / contact info, live-captured).
        Click each in turn until a dialog/section containing one
        of the markers appears; close anything else opened."""
        assert self.session is not None
        count = await self.session.count_by_name("Change")
        for index in range(count):
            if not await self.session.click_nth_by_name(
                    "Change", index):
                continue
            await asyncio.sleep(1.5)
            text = (await self.session.page_text()).lower()
            if any(marker in text for marker in markers):
                return True
            closed = await self.session.click_by_names([r"^close$"])
            if not closed:
                await self.session.press_escape()
            await asyncio.sleep(0.5)
        return False

    async def _select_pickup_store(self, task: dict,
                                   required: bool) -> None:
        assert self.session is not None
        zip_code = task.get("pickup_zip")
        store = task.get("pickup_store")
        if not zip_code and not store:
            return  # page default store; API allows this
        # Open the store picker if there is one. Checkout's
        # unselected state has an exact button id (live HTML
        # 2026-12-27: #choosePickupLocationButton).
        opened = await self.session.click_css(
            ["#choosePickupLocationButton"])
        if not opened:
            opened = await self.session.click_by_names(
                STORE_SEARCH_NAMES)
        if not opened:
            opened = await self.session.click_label_patterns(
                STORE_SEARCH_NAMES)
        if not opened:
            # Guest/signed-in pickup checkout: the pickup-location
            # 'Change' button opens the store drawer (headings
            # 'Select Pickup Location' / 'Choose Pickup Store').
            opened = await self._click_change_until(
                ["select pickup location", "choose pickup store",
                 "zip or city, state"])
        if opened:
            await asyncio.sleep(1.5)
        if zip_code:
            # Drawer textbox 'Zip or City, State' + 'Go!' button
            # (live-captured).
            filled = False
            for label in STORE_ZIP_LABELS:
                filled = await self.session.fill_by_label(
                    label, str(zip_code))
                if filled:
                    break
            if not filled:
                filled = await self.session.fill_first(
                    GUEST_FIELD_CSS["pickup_zip"], str(zip_code))
            if filled:
                await self.session.click_by_names(
                    [r"^go!$", r"^search$", r"find stores",
                     r"check availability"])
                await asyncio.sleep(2)
        # Full store workflow (live drawer HTML 2026-12-26):
        # JS-pick an available store ('Pick up here'
        # button[data-store-id] in .sam-show on the product
        # page; Select/Pick-up rows at checkout), preferring
        # the named store, then 'Available today', never an
        # 'Unavailable for pickup' row. Retry while the drawer
        # renders, then verify it closed.
        picked_info = None
        for _ in range(4):
            picked_info = await self.session.pick_store_js(store)
            if picked_info:
                break
            await asyncio.sleep(2)
        picked = bool(picked_info)
        if not picked and store:
            picked = await self.session.click_label_patterns(
                [store.replace(" ", r"\s+")])
        if not picked:
            picked = await self.session.click_by_names(
                STORE_SELECT_NAMES)
        if not picked:
            if required and (opened or store):
                raise NeedsManual(
                    f"no selectable pickup store for ZIP "
                    f"{zip_code} (all shown stores unavailable "
                    "or drawer did not render); human needed")
            return
        await asyncio.sleep(2)
        await self._fail_if_manual(task)
        name = (picked_info or {}).get("name") or store or "-"
        store_id = (picked_info or {}).get("store_id") or "-"
        self.db.log_event(
            task["id"], None,
            f"pickup store selected: {name} "
            f"(store_id={store_id}, ZIP {zip_code or '-'})")

    # -- guest checkout ------------------------------------------------
    def _guest_details(self, task: dict) -> dict:
        blob = task.get("guest_details_enc")
        if not blob or self.box is None:
            raise NeedsManual(
                "guest task has no encrypted guest details "
                "(BOT_MASTER_KEY required)")
        try:
            return json.loads(self.box.decrypt(blob))
        except Exception as exc:
            raise NeedsManual(
                "guest details could not be decrypted") from exc

    async def _fill_field(self, field: str, value,
                          labels_map: dict | None = None,
                          css_map: dict | None = None) -> bool:
        assert self.session is not None
        labels_map = labels_map or GUEST_FIELD_LABELS
        css_map = css_map or GUEST_FIELD_CSS
        if value is None or str(value) == "":
            return True  # optional/empty: nothing to fill
        if field == "state":
            # Live Best Buy: combobox 'State', native select of
            # state codes. P.C. Richard label pending capture.
            for state_label in labels_map.get("state", ["State"]):
                if await self.session.select_by_label(
                        state_label, str(value)):
                    return True
                if await self.session.select_by_label(
                        state_label, str(value), exact=False):
                    return True
        for label in labels_map.get(field, []):
            # Exact live-captured label first, then looser match.
            if await self.session.fill_by_label(
                    label, str(value), exact=True):
                return True
            if await self.session.fill_by_label(label, str(value)):
                return True
        css = css_map.get(field, [])
        if field == "state":
            if await self.session.select_first(css, str(value)):
                return True
        if await self.session.fill_first(css, str(value)):
            return True
        keywords = {
            "email": ["email"],
            "phone": ["phone", "tel"],
            "first_name": ["first"],
            "last_name": ["last"],
            "address_line1": ["street", "address"],
            "city": ["city"],
            "zip": ["zip", "postal"],
            "card_number": ["card"],
            "card_expiry": ["expir"],
            "card_cvv": ["security", "cvv"],
        }.get(field, [field.replace("_", " ")])
        return await self.session.fill_js(keywords, str(value))

    async def _fill_guest_fields(self, task: dict, details: dict,
                                 fields: list[str],
                                 labels_map: dict | None = None,
                                 css_map: dict | None = None) -> list[str]:
        """Fill the named guest fields; return names not filled.
        Field NAMES may be logged; values -- above all card
        number/CVV -- are never logged."""
        missing = []
        for field in fields:
            value = details.get(field)
            if value is None or str(value) == "":
                if field not in ("address_line2", "card_name"):
                    missing.append(field + " (not supplied)")
                continue
            if not await self._fill_field(field, value,
                                          labels_map, css_map):
                missing.append(field)
        if missing:
            self.db.log_event(
                task["id"], None,
                "guest fields not filled on this step: "
                + ", ".join(missing))
        return missing

    async def _edit_pickup_person(self, task: dict,
                                  details: dict) -> None:
        """Guest pickup: if the Pickup person section does not
        already show the requested person, open the live-captured
        'Edit Pickup Person' dialog via its 'Change' button and
        fill exact labels, then Confirm. Values never logged."""
        assert self.session is not None
        text = await self.session.page_text()
        if "pickup person" not in text.lower():
            self.db.log_event(
                task["id"], None,
                "Pickup person section not shown on this page; "
                "skipping pickup-person edit")
            return
        person = {
            "first_name": details.get("pickup_first_name")
            or details.get("first_name"),
            "last_name": details.get("pickup_last_name")
            or details.get("last_name"),
            "email": details.get("pickup_email")
            or details.get("email"),
            "phone": details.get("pickup_phone")
            or details.get("phone"),
        }
        if all(str(v) in text for v in person.values() if v):
            self.db.log_event(task["id"], None,
                              "pickup person already matches")
            return
        # Live 2026-12-27 screenshot: Pickup person defaults to
        # 'You (Name on billing address)' — the billing name
        # filled later IS the pickup person, no edit needed.
        # Only edit when a different pickup person was asked for.
        pickup_specific = any(
            details.get(k) for k in
            ("pickup_first_name", "pickup_last_name",
             "pickup_email", "pickup_phone"))
        if not pickup_specific and (
                "name on billing address" in text.lower()):
            self.db.log_event(
                task["id"], None,
                "pickup person: 'You (Name on billing address)' "
                "default; skipping edit, billing name applies")
            return
        # Live fulfillment page (2026-12-26/27) renders
        # 'Store pickup person' First/Last name INLINE, not
        # behind a dialog. Expand the section and fill inline
        # first; the Edit dialog is only a fallback.
        await self.session.dismiss_popups()
        # Expand the Pickup details accordion (clicking the
        # 'Pickup person' heading itself can collapse it).
        await self.session.click_label_patterns(
            [r"^pickup details$"], timeout_ms=3_000)
        await asyncio.sleep(1)
        inline_missing = ["first_name", "last_name"]
        for _ in range(3):
            still = []
            for field in inline_missing:
                value = person.get(field)
                if not value:
                    still.append(field)
                    continue
                filled = await self.session.fill_by_label(
                    PICKUP_PERSON_LABELS[field], str(value),
                    exact=True)
                if not filled:
                    filled = await self._fill_field(field, value)
                if not filled:
                    still.append(field)
            inline_missing = still
            if not inline_missing:
                break
            await asyncio.sleep(2)
        self.db.log_event(
            task["id"], None,
            "pickup person inline fill missing: "
            + (", ".join(inline_missing) or "none"))
        if not inline_missing:
            self.db.log_event(
                task["id"], None,
                "pickup person filled inline "
                "(Store pickup person section)")
            return
        opened = await self._click_change_until(
            [PICKUP_PERSON_DIALOG.lower()])
        if not opened:
            raise NeedsManual(
                "'Edit Pickup Person' dialog not found via Change "
                "buttons; human needed")
        missing = []
        for field, label in PICKUP_PERSON_LABELS.items():
            value = person.get(field)
            filled = bool(value) and await self.session.fill_by_label(
                label, str(value), exact=True)
            if not filled and value:
                filled = await self._fill_field(field, value)
            if not filled:
                missing.append(field)
        if missing:
            raise NeedsManual(
                "pickup person fields not filled: "
                + ", ".join(missing))
        if not await self.session.click_by_names([r"^confirm$"]):
            raise NeedsManual(
                "pickup person Confirm button not found")
        await asyncio.sleep(1.5)
        self.db.log_event(task["id"], None,
                          "pickup person updated via Edit Pickup "
                          "Person dialog")

    async def _fill_billing_address(self, task: dict,
                                    details: dict,
                                    labels_map: dict | None = None,
                                    css_map: dict | None = None) -> None:
        """Billing address section (live-captured heading + 'Add
        new' button; input fields behind 'Add new' UNVERIFIED).
        No same-as-shipping checkbox exists live. Billing labels
        duplicate shipping labels, so fill the LAST match. If the
        section is absent, nothing to do; if fields cannot be
        filled after 'Add new', park NEEDS_MANUAL."""
        assert self.session is not None
        if "billing address" not in (
                await self.session.page_text()).lower():
            return
        fields = ["first_name", "last_name", "address_line1",
                  "address_line2", "city", "state", "zip"]

        async def fill_all() -> list[str]:
            missing = []
            for field in fields:
                value = details.get(field)
                if value is None or str(value) == "":
                    if field != "address_line2":
                        missing.append(field)
                    continue
                filled = False
                if field == "state":
                    for state_label in (labels_map
                                        or GUEST_FIELD_LABELS).get(
                                            "state", ["State"]):
                        filled = await self.session.select_by_label(
                            state_label, str(value), last=True)
                        if filled:
                            break
                if not filled:
                    for label in (labels_map
                                  or GUEST_FIELD_LABELS).get(field, []):
                        if await self.session.fill_by_label(
                                label, str(value), exact=True,
                                last=True):
                            filled = True
                            break
                if not filled:
                    missing.append(field)
            return missing

        # Apt field hides behind '+ Add Apt #, Suite, Floor
        # (optional)' (live 2026-12-27); reveal it first when an
        # address_line2 value was supplied.
        if details.get("address_line2"):
            await self.session.click_by_names(
                [r"add apt"], timeout_ms=3_000)
            await asyncio.sleep(1)
        missing = await fill_all()
        if missing:
            # Older render: fields behind 'Add new'. The
            # 2026-12-27 render shows billing inline after the
            # card number is typed, with no 'Add new'.
            if await self.session.click_by_names([r"^add new$"]):
                await asyncio.sleep(1.5)
                missing = await fill_all()
        if missing:
            raise NeedsManual(
                "billing address fields not filled (unverified "
                "selectors behind 'Add new'): "
                + ", ".join(missing))
        self.db.log_event(task["id"], None,
                          "billing address filled")

    async def _guest_checkout(self, task: dict) -> None:
        assert self.session is not None
        details = self._guest_details(task)
        clicked = await self.session.click_by_names(CHECKOUT_NAMES)
        if not clicked:
            clicked = await self.session.click_css(
                CSS_FALLBACKS["checkout"])
        if not clicked and await self.session.kind() not in (
                PageKind.CHECKOUT, PageKind.SIGNIN):
            raise NeedsManual("Checkout button not found (guest)")
        for _ in range(6):
            await asyncio.sleep(1.5)
            if await self.session.kind() in (
                    PageKind.SIGNIN, PageKind.CHECKOUT,
                    PageKind.TWO_FA):
                break
        await self._fail_if_manual(task)
        # Sign-in wall: choose guest, never sign in. 'Continue as
        # Guest' role varies link/button between renders;
        # click_by_names matches exact text across both roles.
        text = await self.session.page_text()
        if await self.session.kind() is PageKind.SIGNIN \
                or guest_option_available(text):
            guest_clicked = await self.session.click_by_names(
                GUEST_NAMES)
            if not guest_clicked:
                guest_clicked = await self.session.click_label_patterns(
                    GUEST_NAMES)
            if not guest_clicked:
                raise NeedsManual(
                    "'Continue as Guest' option not found "
                    "(link or button); human needed")
            await asyncio.sleep(2)
            self.db.log_event(task["id"], None,
                              "guest checkout entered")
        # Section 1 'Contact info' (live-captured): valid email
        # AND phone are required to unlock later accordion
        # sections. Exact accessible labels, then the page's only
        # 'Continue' button.
        if not details.get("phone"):
            raise NeedsManual(
                "guest checkout requires a phone number "
                "(Contact info section)")
        # The fulfillment page renders sections as accordions;
        # Contact info labels can be in page text while inputs
        # are collapsed/hidden (live 2026-12-26 task #7). Expand
        # the section and retry the fills while it renders.
        await self.session.dismiss_popups()
        await self.session.click_label_patterns(
            [r"^contact info$"], timeout_ms=3_000)
        email_ok = phone_ok = False
        for _ in range(5):
            if not email_ok:
                email_ok = await self.session.fill_by_label(
                    GUEST_CONTACT_LABELS["email"],
                    str(details.get("email")), exact=True)
                if not email_ok:
                    email_ok = await self._fill_field(
                        "email", details.get("email"))
            if not phone_ok:
                phone_ok = await self.session.fill_by_label(
                    GUEST_CONTACT_LABELS["phone"],
                    str(details["phone"]), exact=True)
                if not phone_ok:
                    phone_ok = await self._fill_field(
                        "phone", details["phone"])
            if email_ok and phone_ok:
                break
            await asyncio.sleep(2)
        self.db.log_event(
            task["id"], None,
            f"guest contact fill email_ok={email_ok} "
            f"phone_ok={phone_ok}")
        if not (email_ok and phone_ok):
            raise NeedsManual(
                "guest Contact info email/phone fields not found "
                "(live-captured labels 'Email address' / "
                "'Phone number'); human needed")
        await self.session.click_by_names([r"^continue$"],
                                           timeout_ms=5_000)
        await asyncio.sleep(2)
        await self._fail_if_manual(task)
        page_text = (await self.session.page_text()).lower()
        for alert in GUEST_VALIDATION_ALERTS:
            if alert in page_text:
                raise NeedsManual(
                    f"guest Contact info rejected: {alert}")
        self.db.log_event(task["id"], None,
                          "guest Contact info submitted")
        # Later accordion sections in order (live-captured):
        # pickup = Pickup details -> Payment method; shipping =
        # Shipping address -> Shipping details -> Payment method
        # (payment already expanded below shipping details).
        await self.select_fulfillment(task, required=True)
        if task.get("fulfillment") == "pickup":
            # Product-page store choice does not always carry
            # into checkout (live 2026-12-27 cookie-clear run:
            # 'Please select a pickup location' + Choose Pickup
            # Location button, payment never rendered).
            await self._select_pickup_store(task, required=True)
            await self._edit_pickup_person(task, details)
        else:
            missing = await self._fill_guest_fields(
                task, details,
                ["first_name", "last_name", "address_line1",
                 "address_line2", "city", "state", "zip"])
            required_missing = [
                m for m in missing
                if not m.startswith("address_line2")]
            if required_missing and "shipping address" in (
                    await self.session.page_text()).lower():
                raise NeedsManual(
                    "shipping address fields not filled: "
                    + ", ".join(required_missing))
            # Shipping address section Continue (live-captured);
            # Shipping details itself has no Continue.
            await self.session.click_by_names(
                [r"^continue$"], timeout_ms=3_000)
            await asyncio.sleep(2)
            await self._fail_if_manual(task)
            await self._select_shipping_speed(task)
        if task["dry_run"]:
            self.db.log_event(
                task["id"], None,
                "guest checkout form walked "
                "(dry-run: card not entered)")
            return
        # Live payment (live-captured): 'Card number' exact label
        # is initially the ONLY card field; typing it immediately
        # reveals 'Expiration date' (MM/YY) + 'Security code'
        # (CVV) exact labels and the Billing address section.
        # No name-on-card field, no same-as-shipping checkbox.
        # Payment section can render collapsed/late after a
        # fresh-cookie run (live 2026-12-27: card field missing
        # once, present the run before): expand + retry.
        missing = ["card_number"]
        for attempt in range(4):
            missing = await self._fill_guest_fields(
                task, details, ["card_number"])
            if not missing:
                break
            self.db.log_event(
                task["id"], None,
                f"card field retry {attempt + 1}/4: expanding "
                "Payment method section")
            await self.session.click_by_names(
                [r"payment method"], timeout_ms=3_000)
            try:
                await self.session.page.mouse.wheel(0, 700)
            except Exception:
                pass
            await asyncio.sleep(2)
        if missing:
            raise NeedsManual(
                "guest Card number field not found "
                "(live-captured label 'Card number')")
        # Wait for expiry/security-code to render after typing.
        blocking = ["card_expiry", "card_cvv"]
        for _ in range(5):
            await asyncio.sleep(1)
            missing = await self._fill_guest_fields(
                task, details, blocking)
            if not missing:
                break
        if missing:
            raise NeedsManual(
                "guest Expiration date/Security code fields not "
                "filled after card number entry: "
                + ", ".join(missing))
        await self._fill_billing_address(task, details)
        self.db.log_event(
            task["id"], None,
            "guest checkout form walked "
            "(live: card entered, not logged)")

    async def guest_confirm(self, task: dict) -> str:
        """Place the guest order. Only reached when dry_run is
        false; re-checks the max-price guard on the checkout total
        immediately before clicking."""
        assert self.session is not None
        if task_site(task) == "pcrichard":
            return await self._pc_place_order(task, "guest")
        product = self._product(task)
        total = parse_price(await self.session.page_text())
        max_price = product.get("max_price")
        if max_price is not None:
            if total is None:
                raise GuardrailStop(
                    "checkout total unreadable; refusing to place "
                    "guest order")
            if total > max_price:
                raise GuardrailStop(
                    f"checkout total {total} over max price "
                    f"{max_price}; guest order not placed")
        clicked = await self.session.click_css(
            ["button[data-track='Place your Order - Docked']",
             "button[data-track*='Place your Order']"])
        if not clicked:
            # Two live 'Place order' buttons (main first, summary
            # second); click_by_names clicks .first() visible.
            clicked = await self.session.click_by_names(
                [r"^place order$", r"place your order"])
        if not clicked:
            raise NeedsManual(
                "Place order button not found (guest)")
        # Poll for confirmation; a declined test/real card stays
        # on checkout with an alert — capture that text so the
        # log says WHY, not just 'not seen' (2026-12-27 live
        # test: Place order clicked, decline text not logged).
        for _ in range(6):
            await asyncio.sleep(2.5)
            await self._fail_if_manual(task)
            text = await self.session.page_text()
            order_number = parse_order_number(text)
            if await self.session.kind() is PageKind.CONFIRMATION \
                    or order_number:
                return order_number or "confirmed-no-number"
            lowered = text.lower()
            for marker in ("declined", "card was declined",
                           "payment could not", "unable to process",
                           "please enter a valid card",
                           "check your card", "payment failed",
                           "something went wrong"):
                if marker in lowered:
                    line = next(
                        (ln.strip() for ln in text.splitlines()
                         if marker in ln.lower()), marker)
                    raise NeedsManual(
                        "payment not accepted after Place order: "
                        + line[:200])
        raise NeedsManual(
            "order confirmation not seen after guest Place order")

    async def handle_2fa(self, task: dict) -> None:
        assert self.session is not None
        config = self._imap_config(task)
        if config is None:
            raise NeedsManual("2FA required but no IMAP account configured")
        # Live 2026-12-22: first code rejected as
        # incorrect/expired. Retry once with a resent code.
        since = getattr(self, "_code_requested_at",
                        self._task_started_at)
        # Mail Date can precede our request timestamp by
        # seconds (live 2026-12-22: mail 12s before since);
        # allow 5 min skew, newest code wins.
        from datetime import timedelta as _td
        since = since - _td(minutes=5)
        for attempt in range(2):
            code = await self.imap_service.wait_for_code(
                config, since=since)
            if not code:
                raise NeedsManual("2FA code did not arrive by email")
            filled = await self.session.fill_by_label(
                "Enter one-time code", code)
            if not filled:
                filled = await self.session.fill_first(
                    CSS_FALLBACKS["code"], code)
            if not filled:
                raise NeedsManual("2FA code field not found")
            clicked = await self.session.click_css(
                ["button[data-track='Enter one-time code - Confirm']",
                 "button.cia-form__controls__submit"])
            if not clicked:
                await self.session.click_by_names(
                    [r"^confirm$", r"verify", r"continue", r"submit"],
                    timeout_ms=5_000)
            await asyncio.sleep(2.5)
            text = (await self.session.page_text()).lower()
            if "incorrect or expired" not in text and \
                    await self.session.kind() is not PageKind.TWO_FA:
                break
            self.db.log_event(task["id"], None,
                              "2FA code rejected; resending")
            since = datetime.now(timezone.utc) - _td(minutes=2)
            await self.session.click_by_names(
                [r"resend code"], timeout_ms=5_000)
            await asyncio.sleep(2)
        await self._fail_if_manual(task)

    async def card_confirm(self, task: dict) -> str:
        """Saved-card checkout: fill CVV from dashboard,
        click Place order (live selector operator
        2026-12-24 data-track Place your Order)."""
        assert self.session is not None
        if task_site(task) == "pcrichard":
            return await self._pc_place_order(task, "account")
        account = self._account(task)
        cvv = None
        if account.get("card_cvv_enc") and self.box:
            cvv = self.box.decrypt(account["card_cvv_enc"])
        if not cvv:
            raise NeedsManual(
                "saved-card checkout but no CVV saved "
                "in dashboard for this account")
        filled = await self.session.fill_by_label(
            "Security code", cvv)
        if not filled:
            filled = await self.session.fill_first(
                ["#cvv", "input[name='cvv']",
                 "input[autocomplete='cc-csc']"], cvv)
        if not filled:
            raise NeedsManual("security code field not found")
        self.db.log_event(task["id"], None,
                          "CVV filled from dashboard")
        clicked = await self.session.click_css(
            ["button[data-track='Place your Order - Docked']",
             "button[data-track*='Place your Order']"])
        if not clicked:
            clicked = await self.session.click_by_names(
                [r"^place order$"])
        if not clicked:
            raise NeedsManual("Place order button not found")
        await asyncio.sleep(5)
        await self._fail_if_manual(task)
        text = await self.session.page_text()
        order_number = parse_order_number(text)
        if await self.session.kind() is PageKind.CONFIRMATION \
                or order_number:
            return order_number or "confirmed-no-number"
        raise NeedsManual(
            "order confirmation not seen after Place order")

    async def paypal_confirm(self, task: dict) -> str:
        assert self.session is not None
        if task_site(task) == "pcrichard":
            raise NeedsManual(
                "PayPal is not supported for P.C. Richard "
                "checkout; use a card")

        async def _confirm() -> str:
            assert self.session is not None
            clicked, popup = await self.session.click_css_popup(
                CSS_FALLBACKS["paypal"])
            if not clicked:
                clicked = await self.session.click_by_names(PAYPAL_NAMES)
            if not clicked:
                raise NeedsManual("PayPal checkout button not found")
            if popup is not None:
                # PayPal popup login (live selectors from
                # operator 2026-12-22): #email then Next.
                account = self._account(task)
                pp_email = account.get("paypal_email")
                pp_pass = None
                if account.get("paypal_password_enc") and self.box:
                    pp_pass = self.box.decrypt(
                        account["paypal_password_enc"])
                if pp_email and pp_pass:
                    try:
                        await popup.fill("#email", pp_email,
                                         timeout=8000)
                        await popup.get_by_role(
                            "button", name="Next").click(timeout=8000)
                        await popup.fill(
                            "#password", pp_pass, timeout=15000)
                        await popup.get_by_role(
                            "button", name="Log In").click(
                                timeout=8000)
                    except Exception as exc:
                        raise NeedsManual(
                            f"PayPal popup login failed: {exc}")
                    await asyncio.sleep(3)
                    for name in ("Complete purchase", "Continue",
                                 "Agree and Continue"):
                        try:
                            btn = popup.get_by_role(
                                "button", name=name).first
                            if await btn.count() and \
                                    await btn.is_visible():
                                await btn.click(timeout=8000)
                                break
                        except Exception:
                            continue
                    await asyncio.sleep(3)
                else:
                    raise NeedsManual(
                        "PayPal popup opened but no PayPal "
                        "email/password saved for this account")
            await asyncio.sleep(2)
            await self._fail_if_manual(task)
            if await self.session.kind() is PageKind.PAYPAL:
                confirmed = await self.session.click_by_names(CONFIRM_NAMES)
                if not confirmed:
                    raise NeedsManual("PayPal confirm button not found")
                await asyncio.sleep(2)
            await self._fail_if_manual(task)
            text = await self.session.page_text()
            order_number = parse_order_number(text)
            if await self.session.kind() is PageKind.CONFIRMATION or order_number:
                return order_number or "confirmed-no-number"
            raise NeedsManual("order confirmation not seen after PayPal")

        return await self.paypal_queue.confirm(_confirm)

    # -- P.C. Richard & Son (pcrichard.com) ---------------------------
    # Mirrors the Best Buy flow structure (product -> cart verify ->
    # checkout -> place order) with selectors from
    # app/pcrichard_selectors.py, live-captured 2027-01-02 (no
    # order/payment/sign-in during capture). Still unverified:
    # account saved cards, exact Place Order button text, card
    # iframe vs main page. Every step fails closed as NEEDS_MANUAL
    # with the tab left open instead of guessing.
    async def _pc_fail_if_blocked(self, task: dict) -> None:
        """403 / 'Web Page Blocked' page: park, never hammer."""
        assert self.session is not None
        text = (await self.session.page_text()).lower()
        if any(m in text for m in pc.BLOCK_MARKERS):
            raise NeedsManual(
                "P.C. Richard showed a block page (403 / Web "
                "Page Blocked); tab left open, not retrying — "
                "wait and try again later or check the IP/proxy")
        await self._fail_if_manual(task)

    async def _pc_dismiss_popups(self, task: dict) -> None:
        assert self.session is not None
        clicked = await self.session.click_by_names(
            pc.POPUP_CLOSE_NAMES, timeout_ms=1_500)
        if clicked:
            self.db.log_event(task["id"], None,
                              "P.C. Richard popup/banner dismissed")
            await asyncio.sleep(1)

    async def _pc_set_zip(self, task: dict, zip_code) -> bool:
        """Set location ZIP via the CHANGE -> 'Change your
        location' modal (placeholder 'Enter ZIP Code', UPDATE).
        Falls back to a direct ZIP field when no CHANGE exists."""
        assert self.session is not None
        if not zip_code:
            return False
        opened = await self.session.click_by_names(
            pc.CHANGE_LOCATION_NAMES, timeout_ms=2_000)
        if opened:
            await asyncio.sleep(1.5)
        filled = await self.session.fill_first(
            ["input[placeholder*='Enter ZIP Code' i]"],
            str(zip_code))
        if not filled:
            for label in pc.ZIP_LABELS:
                filled = await self.session.fill_by_label(
                    label, str(zip_code), exact=True)
                if filled:
                    break
        if not filled:
            filled = await self.session.fill_first(
                pc.ZIP_CSS, str(zip_code))
        if not filled:
            if opened:
                await self.session.press_escape()
            return False
        clicked = await self.session.click_by_names(
            pc.ZIP_UPDATE_NAMES, timeout_ms=3_000)
        await asyncio.sleep(2)
        self.db.log_event(
            task["id"], None,
            f"P.C. Richard ZIP set to {zip_code} "
            f"(update clicked={clicked})")
        return True

    async def _pc_goto_product(self, task: dict,
                               product: dict) -> None:
        """Product page by link, or model search -> result click."""
        assert self.session is not None and self.session.page
        await self.session.goto(product["url"])
        await asyncio.sleep(2)
        await self._pc_fail_if_blocked(task)
        await self._pc_dismiss_popups(task)
        text = await self.session.page_text()
        if "add to cart" in text.lower():
            return
        # Search-results landing (/search?q={model}): click the
        # result whose link/text contains the exact model. Never
        # click a different model's result.
        model = str(product.get("sku") or "").strip()
        if model:
            page = self.session.page
            for selector in (f"a[href*='{model}' i]",
                             f"a:has-text('{model}')"):
                try:
                    loc = page.locator(selector).first
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=10_000)
                        await asyncio.sleep(2)
                        await self._pc_fail_if_blocked(task)
                        await self._pc_dismiss_popups(task)
                        self.db.log_event(
                            task["id"], None,
                            f"P.C. Richard search result opened "
                            f"for model {model} url={page.url}")
                        return
                except NeedsManual:
                    raise
                except Exception:
                    continue
            raise NeedsManual(
                f"P.C. Richard: no product result found for "
                f"model {model}; human needed")
        raise NeedsManual(
            "P.C. Richard product page did not show an "
            "ADD TO CART button; human needed")

    async def _pc_fill_email_password(self, task: dict,
                                      email_last: bool = False
                                      ) -> None:
        """Email (+ password when shown). Checkoutlogin has two
        'Email Address *' fields: returning first, guest last.
        /login is email-first: CONTINUE reveals the password."""
        assert self.session is not None
        account = self._account(task)
        password = None
        if account.get("password_enc") and self.box:
            password = self.box.decrypt(account["password_enc"])
        if not password:
            raise NeedsManual(
                "P.C. Richard sign-in required but no password "
                "saved in the dashboard for this account")
        filled = False
        for label in pc.EMAIL_LABELS:
            filled = await self.session.fill_by_label(
                label, account["email"], exact=True,
                last=email_last)
            if filled:
                break
        if not filled:
            filled = await self.session.fill_first(
                pc.EMAIL_CSS, account["email"])
        if not filled:
            raise NeedsManual(
                "P.C. Richard sign-in email field not found")
        # Password may only appear after CONTINUE (email-first).
        for _ in range(2):
            filled = False
            for label in pc.PASSWORD_LABELS:
                filled = await self.session.fill_by_label(
                    label, password, exact=True)
                if filled:
                    break
            if not filled:
                filled = await self.session.fill_first(
                    pc.PASSWORD_CSS, password)
            if filled:
                break
            if not await self.session.click_by_names(
                    pc.CONTINUE_NAMES, timeout_ms=3_000):
                break
            await asyncio.sleep(2)
        if not filled:
            raise NeedsManual(
                "P.C. Richard sign-in password field not found")
        clicked = await self.session.click_by_names(pc.SIGNIN_NAMES)
        if not clicked:
            clicked = await self.session.click_by_names(
                pc.CONTINUE_NAMES, timeout_ms=3_000)
        if not clicked:
            raise NeedsManual(
                "P.C. Richard SIGN IN button not found")
        await asyncio.sleep(3)
        await self._pc_fail_if_blocked(task)
        text = (await self.session.page_text()).lower()
        for marker in pc.SIGNIN_ERROR_MARKERS:
            if marker in text:
                raise NeedsManual(
                    "P.C. Richard sign-in rejected; check the "
                    "account email/password in the dashboard")
        self.db.log_event(task["id"], None,
                          "P.C. Richard sign-in submitted")

    async def _pc_ensure_logged_in(self, task: dict) -> bool:
        """Account profile: strong signed-in markers -> through;
        else email-first sign-in at /login?rurl=1."""
        assert self.session is not None
        text = (await self.session.page_text()).lower()
        if any(m in text for m in pc.SIGNED_IN_MARKERS):
            self.db.log_event(
                task["id"], None,
                "P.C. Richard profile already signed in")
            return True
        self.db.log_event(
            task["id"], None,
            "P.C. Richard profile signed out; signing in")
        await self.session.goto(pc.SIGNIN_URL, attempts=1)
        await asyncio.sleep(2)
        await self._pc_fail_if_blocked(task)
        await self._pc_dismiss_popups(task)
        await self._pc_fill_email_password(task)
        text = (await self.session.page_text()).lower()
        if any(m in text for m in pc.SIGNED_IN_MARKERS) \
                or "sign in" not in text:
            self.db.log_event(task["id"], None,
                              "P.C. Richard login confirmed")
            return True
        raise NeedsManual(
            "P.C. Richard login not confirmed; stopping "
            "before the product page")

    async def _pc_decline_upsells(self, task: dict) -> None:
        """Decline warranty/protection upsells if one appears
        (none seen live: protection is only a 'Learn More' link
        in cart, never auto-added). Only clicks while upsell
        wording is on the page."""
        assert self.session is not None
        for _ in range(3):
            text = (await self.session.page_text()).lower()
            if not any(m in text for m in pc.UPSELL_MARKERS):
                return
            clicked = await self.session.click_by_names(
                pc.UPSELL_DECLINE_NAMES, timeout_ms=3_000)
            if not clicked:
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard upsell shown but no decline "
                    "option matched; cart verify will judge")
                return
            self.db.log_event(
                task["id"], None,
                "P.C. Richard warranty/protection upsell declined")
            await asyncio.sleep(1.5)

    async def _pc_add_to_cart(self, task: dict) -> CartSnapshot:
        assert self.session is not None and self.session.page
        product = self._product(task)
        model = str(product.get("sku") or "").strip()
        quantity = int(product.get("quantity") or 1)
        # Clear leftover cart items first (a leftover item would
        # break qty/total verification).
        if product["url"].startswith("http"):
            try:
                await self.session.goto(pc.CART_URL, attempts=1)
                await asyncio.sleep(2)
                await self._pc_fail_if_blocked(task)
                for _ in range(10):
                    removed = await self.session.click_by_names(
                        pc.REMOVE_NAMES, timeout_ms=2_000)
                    if not removed:
                        break
                    await asyncio.sleep(1.5)
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard cart cleared before add")
            except NeedsManual:
                raise
            except Exception as exc:
                self.db.log_event(
                    task["id"], None,
                    f"P.C. Richard cart clear skipped: {exc}")
            await self._pc_goto_product(task, product)
        snapshot = CartSnapshot(sku=model or None, quantity=0,
                                total=None)
        for cycle in range(2):
            text = await self.session.page_text()
            lowered = text.lower()
            if any(m in lowered for m in pc.OUT_OF_STOCK_MARKERS) \
                    and "add to cart" not in lowered:
                raise NeedsManual(
                    "P.C. Richard product is out of stock / "
                    "not available online")
            # Wrong-product guard: requested model must be on the
            # page ("Item # X | Model # X") or in its URL.
            if model and model.lower() not in lowered \
                    and model.lower() not in \
                    self.session.page.url.lower():
                raise NeedsManual(
                    f"P.C. Richard product page does not show "
                    f"model {model}; refusing to add a "
                    "different product")
            price = parse_price(text)
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard product verified model="
                f"{model or '-'} price={price} qty={quantity}")
            # Qty steppers can be disabled in cart (live), so set
            # quantity here on the product page spinbutton.
            if quantity > 1:
                filled = False
                for label in pc.QUANTITY_LABELS:
                    filled = await self.session.fill_by_label(
                        label, str(quantity), exact=True)
                    if filled:
                        break
                if not filled:
                    filled = await self.session.fill_first(
                        pc.QUANTITY_CSS, str(quantity))
                if not filled:
                    raise NeedsManual(
                        "P.C. Richard quantity spinbutton not "
                        f"found; cannot set quantity {quantity}")
            # Location ZIP pre-set (product box "Delivery to
            # {ZIP} / CHANGE"); cart re-checks it as required.
            zip_code = task.get("pickup_zip")
            if zip_code and product["url"].startswith("http"):
                await self._pc_set_zip(task, zip_code)
            clicked = await self.session.click_by_names(
                pc.ADD_TO_CART_NAMES)
            if not clicked:
                clicked = await self.session.click_css(
                    pc.ADD_TO_CART_CSS)
            if not clicked:
                raise NeedsManual(
                    "P.C. Richard ADD TO CART button not found")
            self.db.log_event(task["id"], None,
                              "P.C. Richard ADD TO CART clicked")
            await asyncio.sleep(2.5)
            await self._pc_fail_if_blocked(task)
            await self._pc_decline_upsells(task)
            # Mini-cart drawer: GO TO CART & CHECKOUT -> /cart.
            if "cart" not in self.session.page.url.lower():
                went = await self.session.click_by_names(
                    pc.GO_TO_CART_NAMES, timeout_ms=3_000)
                if went:
                    self.db.log_event(
                        task["id"], None,
                        "P.C. Richard mini-cart: went to cart")
                    await asyncio.sleep(2)
                else:
                    cart_url = (
                        urljoin(product["url"],
                                "pcrichard-cart.html")
                        if product["url"].startswith("file:")
                        else pc.CART_URL)
                    await self.session.goto(cart_url)
                    await asyncio.sleep(2)
            await self._pc_fail_if_blocked(task)
            await self._pc_decline_upsells(task)
            text = await self.session.page_text()
            qty_match = re.search(
                r"(?:qty|quantity)[:\s]*(\d+)", text, re.I)
            if not qty_match:
                qty_match = re.search(
                    r"shopping cart \((\d+) item", text, re.I)
            snapshot = CartSnapshot(
                sku=pc.parse_model(text, self.session.page.url)
                or model or None,
                quantity=(int(qty_match.group(1)) if qty_match
                          else quantity),
                total=parse_price(text),
            )
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard cart model={snapshot.sku} "
                f"qty={snapshot.quantity} total={snapshot.total}")
            if any(m in text.lower()
                   for m in pc.CART_EMPTY_MARKERS):
                self.db.log_event(
                    task["id"], None,
                    f"P.C. Richard cart empty after add "
                    f"(cycle {cycle + 1}/2); retrying")
                if cycle < 1:
                    await self._pc_goto_product(task, product)
                    continue
                return snapshot
            if snapshot.quantity != quantity:
                # Cart steppers may be disabled: a human fixes
                # quantity, the bot never pays for the wrong qty.
                raise NeedsManual(
                    f"P.C. Richard cart quantity "
                    f"{snapshot.quantity} != requested "
                    f"{quantity} (cart steppers may be "
                    "disabled); human needed")
            return snapshot
        return snapshot

    async def _pc_select_cart_fulfillment(
            self, task: dict, details: dict | None) -> None:
        """On the cart page: set ZIP, then In-Store Pickup or
        Parcel Delivery radio; named store via More Locations."""
        assert self.session is not None
        fulfillment = task.get("fulfillment") or "delivery"
        zip_code = task.get("pickup_zip") or (
            (details or {}).get("zip"))
        if zip_code:
            await self._pc_set_zip(task, zip_code)
        names = pc.fulfillment_names(fulfillment)
        clicked = await self.session.click_label_patterns(names)
        if not clicked:
            clicked = await self.session.click_by_names(names)
        text = await self.session.page_text()
        if clicked:
            await asyncio.sleep(1.5)
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard cart fulfillment selected: "
                f"{fulfillment}")
        elif pc.fulfillment_available(text, fulfillment):
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard {fulfillment} shown in cart but "
                "no clickable radio matched; assuming the "
                "pre-checked option")
        else:
            raise NeedsManual(
                f"P.C. Richard {fulfillment} option not found "
                "in cart after ZIP set; human needed")
        if fulfillment != "pickup":
            return
        store = task.get("pickup_store")
        if not store:
            pickup_line = next(
                (ln.strip() for ln in text.splitlines()
                 if "pickup at" in ln.lower()), "")
            self.db.log_event(
                task["id"], None,
                "P.C. Richard pickup store: page default"
                + (f" ({pickup_line})" if pickup_line else ""))
            return
        if store.lower() in text.lower():
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard pickup store already shown: "
                f"{store}")
            return
        # More Locations -> Select Pickup Location modal.
        opened = await self.session.click_by_names(
            pc.MORE_LOCATIONS_NAMES, timeout_ms=3_000)
        if not opened:
            opened = await self.session.click_label_patterns(
                pc.MORE_LOCATIONS_NAMES, timeout_ms=3_000)
        if not opened:
            raise NeedsManual(
                f"P.C. Richard: More Locations not found; "
                f"cannot choose store {store}")
        await asyncio.sleep(1.5)
        if zip_code:
            await self.session.fill_first(
                ["input[placeholder*='Enter ZIP Code' i]"],
                str(zip_code))
            await self.session.click_by_names(
                pc.STORE_SEARCH_NAMES_LIVE, timeout_ms=3_000)
            await asyncio.sleep(2)
        picked = await self.session.click_label_patterns(
            [re.escape(store).replace(r"\ ", r"\s+")])
        if not picked:
            raise NeedsManual(
                f"P.C. Richard pickup store {store} not found "
                f"near ZIP {zip_code}; human needed")
        await self.session.click_by_names(
            pc.ZIP_UPDATE_NAMES, timeout_ms=3_000)
        await asyncio.sleep(1.5)
        self.db.log_event(
            task["id"], None,
            f"P.C. Richard pickup store selected: {store}")

    async def _pc_fill_fields(self, task: dict, details: dict,
                              fields: list[str]) -> list[str]:
        return await self._fill_guest_fields(
            task, details, fields,
            labels_map=pc.FIELD_LABELS, css_map=pc.FIELD_CSS)

    async def _pc_delivery_address(self, task: dict,
                                   details: dict) -> None:
        """stage=shipping Delivery Address -> CONTINUE TO
        DELIVERY METHOD -> address verification modal -> delivery
        method -> CONTINUE TO PAYMENT."""
        assert self.session is not None
        fields = ["first_name", "last_name", "address_line1",
                  "address_line2", "phone", "city", "state",
                  "zip"]
        if not details.get("address_line1"):
            # Account mode without a dashboard address: the
            # account's saved address should be prefilled; only
            # advance. A disabled CONTINUE below parks manual.
            self.db.log_event(
                task["id"], None,
                "P.C. Richard delivery address assumed saved "
                "on the account")
            missing = []
        else:
            missing = await self._pc_fill_fields(
                task, details, fields)
        # Address 1 autocomplete can overwrite City/State:
        # re-fill those three after everything else.
        await self._pc_fill_fields(
            task, details, ["city", "state", "zip"])
        required = [m for m in missing
                    if not m.startswith("address_line2")]
        page_now = (await self.session.page_text()).lower()
        blocking = [
            m for m in required
            if any(label.lower() in page_now
                   for label in pc.FIELD_LABELS.get(
                       m.split(" ")[0], []))]
        if blocking:
            raise NeedsManual(
                "P.C. Richard delivery address fields not "
                "filled: " + ", ".join(blocking)
                + " (State list may only offer the local "
                  "delivery area)")
        clicked = await self.session.click_by_names(
            pc.CONTINUE_TO_DELIVERY_NAMES, timeout_ms=5_000)
        if not clicked:
            # Already past shipping (saved address / resumed
            # stage): delivery-method or payment wording decides.
            text = (await self.session.page_text()).lower()
            if "delivery method" in text or "payment" in text:
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard already past delivery address")
            else:
                raise NeedsManual(
                    "P.C. Richard CONTINUE TO DELIVERY METHOD "
                    "button not found or disabled (address "
                    "incomplete? phone must be a valid "
                    "non-toll-free number)")
        await asyncio.sleep(2.5)
        await self._pc_fail_if_blocked(task)
        await self._pc_address_verification(task, details)
        text = (await self.session.page_text()).lower()
        if "invalid" in text and "phone" in text:
            raise NeedsManual(
                "P.C. Richard rejected the phone number "
                "(strict validation: 555/toll-free numbers "
                "fail); a real buyer phone is required")
        # Delivery Method: cheapest/free by default; express
        # only when the request asked for it.
        speed = task.get("shipping_speed") or "standard"
        patterns = (pc.DELIVERY_METHOD_EXPRESS
                    if speed == "express"
                    else pc.DELIVERY_METHOD_STANDARD)
        picked = await self.session.click_label_patterns(
            patterns, timeout_ms=3_000)
        self.db.log_event(
            task["id"], None,
            f"P.C. Richard delivery method speed={speed} "
            f"selected={picked}")
        clicked = await self.session.click_by_names(
            pc.CONTINUE_TO_PAYMENT_NAMES, timeout_ms=5_000)
        if not clicked:
            text = (await self.session.page_text()).lower()
            if "select payment method" not in text \
                    and "card number" not in text:
                raise NeedsManual(
                    "P.C. Richard CONTINUE TO PAYMENT button "
                    "not found after delivery method")
        await asyncio.sleep(2)
        await self._pc_fail_if_blocked(task)

    async def _pc_address_verification(self, task: dict,
                                       details: dict) -> None:
        """Address verification modal. Unverifiable (only EDIT
        ADDRESS, no override) -> NEEDS_MANUAL. Near-match ->
        'Use Address as Entered' only on exact buyer match;
        never silently accept the suggested address."""
        assert self.session is not None
        text = await self.session.page_text()
        lowered = text.lower()
        if not any(m in lowered
                   for m in pc.ADDRESS_VERIFY_MARKERS):
            return
        if "use address as entered" not in lowered:
            raise NeedsManual(
                "P.C. Richard could not verify the delivery "
                "address and offers no use-as-entered override "
                "(only EDIT ADDRESS); human needed — check the "
                "buyer address")
        entered = str(details.get("address_line1") or "").lower()
        zip_code = str(details.get("zip") or "")
        if entered and entered in lowered \
                and (not zip_code or zip_code in text):
            picked = await self.session.click_label_patterns(
                pc.USE_AS_ENTERED_NAMES)
            if picked:
                await self.session.click_by_names(
                    pc.CONTINUE_NAMES, timeout_ms=3_000)
                await asyncio.sleep(2)
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard address verification: kept "
                    "address as entered (exact match)")
                return
        raise NeedsManual(
            "P.C. Richard suggests a different delivery "
            "address; not changing the buyer address without "
            "a human — tab left open")

    async def _pc_checkout(self, task: dict) -> None:
        assert self.session is not None
        guest = is_guest_task(task)
        details = {}
        if guest or task.get("guest_details_enc"):
            details = self._guest_details(task)
        # Cart stage: ZIP + pickup/delivery radios live here.
        await self._pc_select_cart_fulfillment(task, details)
        clicked = await self.session.click_by_names(
            pc.CHECKOUT_NAMES)
        if not clicked:
            clicked = await self.session.click_css(
                pc.CHECKOUT_CSS)
        if not clicked:
            raise NeedsManual(
                "P.C. Richard SECURE CHECKOUT button not found")
        await asyncio.sleep(2.5)
        await self._pc_fail_if_blocked(task)
        await self._pc_dismiss_popups(task)
        text = await self.session.page_text()
        if guest:
            # /checkoutlogin guest section: own Email Address *
            # (LAST email field) + CONTINUE AS GUEST.
            if not details.get("email"):
                raise NeedsManual(
                    "P.C. Richard guest checkout requires an "
                    "email address")
            filled = False
            for label in pc.EMAIL_LABELS:
                filled = await self.session.fill_by_label(
                    label, str(details["email"]), exact=True,
                    last=True)
                if filled:
                    break
            if not filled:
                raise NeedsManual(
                    "P.C. Richard guest email field not found "
                    "on checkoutlogin")
            entered = await self.session.click_by_names(
                [r"^continue as guest$"])
            if not entered:
                raise NeedsManual(
                    "P.C. Richard CONTINUE AS GUEST button "
                    "not found")
            await asyncio.sleep(2.5)
            await self._pc_fail_if_blocked(task)
            self.db.log_event(
                task["id"], None,
                "P.C. Richard guest checkout entered")
        else:
            # Returning form: Email Address * + Password * +
            # SIGN IN (first email field).
            if "password" in \
                    (await self.session.page_text()).lower():
                await self._pc_fill_email_password(task)
                await asyncio.sleep(2)
                text = (await self.session.page_text()).lower()
                if "checkout" not in text \
                        and "delivery" not in text \
                        and "payment" not in text:
                    product = self._product(task)
                    if product["url"].startswith("http"):
                        await self.session.goto(
                            pc.CHECKOUT_URL)
                        await asyncio.sleep(2)
        fulfillment = task.get("fulfillment") or "delivery"
        if fulfillment == "delivery":
            if guest:
                await self._pc_delivery_address(task, details)
            else:
                address = self._address(task)
                if address is not None:
                    name = (address.name or "").split()
                    await self._pc_delivery_address(task, {
                        "first_name": name[0] if name else "",
                        "last_name": " ".join(name[1:]),
                        "phone": address.phone,
                        "address_line1": address.line1,
                        "address_line2": address.line2,
                        "city": address.city,
                        "state": address.state,
                        "zip": address.zip})
                else:
                    self.db.log_event(
                        task["id"], None,
                        "P.C. Richard account delivery: no "
                        "address in dashboard; using the "
                        "address saved on the account")
                    await self._pc_delivery_address(task, {})
        else:
            # Pickup: stage=deliveryMethods directly, store
            # shown, CONTINUE TO PAYMENT. No pickup-person
            # fields before payment (live-captured).
            text = await self.session.page_text()
            if "in-store pickup" not in text.lower():
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard pickup stage text not seen; "
                    "continuing to payment check")
            clicked = await self.session.click_by_names(
                pc.CONTINUE_TO_PAYMENT_NAMES, timeout_ms=5_000)
            if not clicked:
                text = (await self.session.page_text()).lower()
                if "select payment method" not in text \
                        and "card number" not in text:
                    raise NeedsManual(
                        "P.C. Richard CONTINUE TO PAYMENT "
                        "button not found on pickup stage")
            await asyncio.sleep(2)
            await self._pc_fail_if_blocked(task)
        await self._pc_payment_stage(task, details)

    async def _pc_fill_card_field(self, field: str,
                                  value) -> bool:
        """Card field on the main page first, then frames
        (iframe use is not conclusively ruled out)."""
        assert self.session is not None and self.session.page
        if await self._fill_field(field, value,
                                  pc.FIELD_LABELS,
                                  pc.FIELD_CSS):
            return True
        page = self.session.page
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            for label in pc.FIELD_LABELS.get(field, []):
                try:
                    loc = frame.get_by_label(label, exact=True).first
                    if await loc.count() \
                            and await loc.is_visible():
                        await loc.fill(str(value))
                        return True
                except Exception:
                    continue
            for selector in pc.FIELD_CSS.get(field, []):
                try:
                    loc = frame.locator(selector).first
                    if await loc.count() \
                            and await loc.is_visible():
                        await loc.fill(str(value))
                        return True
                except Exception:
                    continue
        return False

    async def _pc_ensure_billing_same(self, task: dict) -> bool:
        """Billing-same checkbox is pre-checked on delivery:
        only click when it is actually unchecked."""
        assert self.session is not None and self.session.page
        try:
            state = await self.session.page.evaluate(
                """() => {
                  const labels = [...document.querySelectorAll(
                    'label')];
                  for (const label of labels) {
                    if (!/billing address is the same/i.test(
                        label.innerText || '')) continue;
                    const box = label.querySelector(
                      'input[type=checkbox]')
                      || document.getElementById(
                        label.htmlFor || '');
                    if (box) return box.checked;
                  }
                  return null;
                }""")
        except Exception:
            state = None
        if state is True:
            self.db.log_event(
                task["id"], None,
                "P.C. Richard billing = shipping already "
                "checked")
            return True
        if state is False:
            clicked = await self.session.click_label_patterns(
                pc.SAME_AS_SHIPPING_NAMES, timeout_ms=2_000)
            if clicked:
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard billing = shipping checked")
            return clicked
        return False

    async def _pc_payment_stage(self, task: dict,
                                details: dict) -> None:
        """stage=payment: select Credit Card, dry-run stops
        before card entry/CONTINUE; live fills card (guest),
        saved-card CVV (account), or dashboard card fallback,
        then clicks payment CONTINUE to reveal Place Order."""
        assert self.session is not None
        text = await self.session.page_text()
        if "select payment method" in text.lower() \
                or "credit card" in text.lower():
            picked = await self.session.click_label_patterns(
                pc.PAYMENT_CARD_NAMES, timeout_ms=3_000)
            self.db.log_event(
                task["id"], None,
                f"P.C. Richard payment method Credit Card "
                f"selected={picked}")
            await asyncio.sleep(1.5)
        if task["dry_run"]:
            self.db.log_event(
                task["id"], None,
                "P.C. Richard checkout walked to payment "
                "(dry-run: card not entered, payment CONTINUE "
                "not clicked)")
            return
        guest = is_guest_task(task)
        if guest:
            await self._pc_fill_full_card(task, details)
        else:
            account = self._account(task)
            cvv = None
            if account.get("card_cvv_enc") and self.box:
                cvv = self.box.decrypt(account["card_cvv_enc"])
            text = (await self.session.page_text()).lower()
            saved_shown = any(m in text
                              for m in pc.SAVED_CARD_MARKERS)
            filled = False
            if cvv and saved_shown:
                filled = await self._pc_fill_card_field(
                    "card_cvv", cvv)
            if filled:
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard saved-card CVV filled from "
                    "dashboard")
            elif details.get("card_number"):
                # Saved card not found: fall back to card
                # details supplied with the request.
                self.db.log_event(
                    task["id"], None,
                    "P.C. Richard saved card not found; using "
                    "card details supplied with the request")
                await self._pc_fill_full_card(task, details)
            else:
                raise NeedsManual(
                    "P.C. Richard saved card not found at "
                    "payment and no card details supplied with "
                    "the request; human needed (saved payment "
                    "methods are unverified)")
        # Payment CONTINUE reveals the Place Order section.
        clicked = await self.session.click_by_names(
            pc.CONTINUE_NAMES, timeout_ms=5_000)
        if not clicked:
            raise NeedsManual(
                "P.C. Richard payment CONTINUE button not "
                "found or disabled (card incomplete?)")
        await asyncio.sleep(2.5)
        await self._pc_fail_if_blocked(task)
        self.db.log_event(
            task["id"], None,
            "P.C. Richard payment CONTINUE clicked; "
            "Place Order section should be open")

    async def _pc_fill_full_card(self, task: dict,
                                 details: dict) -> None:
        # Name on Card is required live; default to buyer name.
        if not details.get("card_name"):
            details = {**details, "card_name": " ".join(
                str(details.get(k) or "") for k in
                ("first_name", "last_name")).strip()}
        missing = []
        for field in ("card_number", "card_expiry", "card_cvv",
                      "card_name"):
            value = details.get(field)
            if not value:
                if field != "card_name":
                    missing.append(field + " (not supplied)")
                continue
            if not await self._pc_fill_card_field(field, value):
                missing.append(field)
        if "card_expiry" in missing and \
                await self._pc_fill_expiry_selects(details):
            missing.remove("card_expiry")
        if missing:
            raise NeedsManual(
                "P.C. Richard card fields not filled: "
                + ", ".join(missing))
        if not await self._pc_ensure_billing_same(task):
            if "billing address" in \
                    (await self.session.page_text()).lower():
                await self._fill_billing_address(
                    task, details, labels_map=pc.FIELD_LABELS,
                    css_map=pc.FIELD_CSS)
        self.db.log_event(
            task["id"], None,
            "P.C. Richard card entered (live, not logged)")

    async def _pc_fill_expiry_selects(self, details: dict) -> bool:
        """Split month/year expiry selects, if that is what the
        page renders instead of one MM / YY textbox."""
        assert self.session is not None
        expiry = str(details.get("card_expiry") or "")
        match = re.match(r"\s*(\d{1,2})\s*/\s*(\d{2,4})\s*$",
                         expiry)
        if not match:
            return False
        month, year = match.group(1).zfill(2), match.group(2)
        if len(year) == 2:
            year = "20" + year
        month_ok = await self.session.select_first(
            pc.EXPIRY_MONTH_CSS, month)
        year_ok = await self.session.select_first(
            pc.EXPIRY_YEAR_CSS, year)
        return bool(month_ok and year_ok)

    async def _pc_place_order(self, task: dict,
                              mode: str) -> str:
        """Click the final Place Order button (exact text
        unverified: PLACE ORDER / Place Order / SUBMIT ORDER
        patterns only) after re-checking max_price, then poll
        for confirmation or a decline reason."""
        assert self.session is not None
        product = self._product(task)
        total = parse_price(await self.session.page_text())
        max_price = product.get("max_price")
        if max_price is not None:
            if total is None:
                raise GuardrailStop(
                    "P.C. Richard checkout total unreadable; "
                    "refusing to place order")
            if total > max_price:
                raise GuardrailStop(
                    f"P.C. Richard checkout total {total} over "
                    f"max price {max_price}; order not placed")
        clicked = await self.session.click_by_names(
            pc.PLACE_ORDER_NAMES)
        if not clicked:
            clicked = await self.session.click_css(
                pc.PLACE_ORDER_CSS)
        if not clicked:
            raise NeedsManual(
                "P.C. Richard Place Order button not found "
                "(exact text unverified); tab left open at "
                "the final step for a human")
        self.db.log_event(
            task["id"], None,
            f"P.C. Richard Place Order clicked ({mode})")
        for _ in range(6):
            await asyncio.sleep(2)
            await self._pc_fail_if_blocked(task)
            text = await self.session.page_text()
            order_number = parse_order_number(text)
            lowered = text.lower()
            if order_number or any(
                    m in lowered for m in pc.CONFIRMATION_MARKERS):
                return order_number or "confirmed-no-number"
            for marker in pc.DECLINE_MARKERS:
                if marker in lowered:
                    line = next(
                        (ln.strip() for ln in text.splitlines()
                         if marker in ln.lower()), marker)
                    raise NeedsManual(
                        "P.C. Richard payment not accepted "
                        "after Place Order: " + line[:200])
        raise NeedsManual(
            "P.C. Richard order confirmation not seen after "
            "Place Order; check the account before retrying "
            "(duplicate-order risk)")

    # -- orchestration --------------------------------------------------
    async def run(self, task_id: int) -> TaskState:
        task = self.db.get_task(task_id, internal=True)
        if task is None:
            raise KeyError(f"task {task_id} not found")
        self._task_started_at = datetime.now(timezone.utc)
        final = TaskState.FAILED
        try:
            await self.assign_proxy(task)
            self.db.set_task_state(task_id, TaskState.PROXY_ASSIGNED)
            await self.restore_session(task)
            self.db.set_task_state(task_id, TaskState.SESSION_RESTORED)
            self.db.set_task_state(task_id, TaskState.LOGIN_CHECK)
            await self.login_check(task)
            assert self.session is not None
            if await self.session.kind() is PageKind.QUEUE:
                self.db.set_task_state(task_id, TaskState.QUEUE_WAIT)
                await self.wait_queue(task)
            await self.select_fulfillment(task, required=False)
            self.db.set_task_state(task_id, TaskState.ADD_TO_CART)
            cart = await self.add_to_cart(task)
            self.db.set_task_state(task_id, TaskState.CART_VERIFY,
                                   f"sku={cart.sku} qty={cart.quantity} total={cart.total}")
            product = self._product(task)
            verify_cart(cart, product.get("sku"), product.get("quantity", 1),
                        product.get("max_price"))
            self.db.set_task_state(task_id, TaskState.CHECKOUT)
            if task["dry_run"]:
                if is_guest_task(task) or task.get("fulfillment"):
                    # Dry-run still proves the new flow end to end:
                    # checkout, guest entry, fulfillment, guest
                    # contact/address form. Card is never typed
                    # and Place order is never clicked.
                    await self.checkout_and_address(task)
                    final = self.db.set_task_state(
                        task_id, TaskState.CANCELLED,
                        "dry-run complete: checkout/fulfillment/guest "
                        "form walked, card not entered, no payment "
                        "attempted")
                    return final
                if getattr(self.settings, "checkout_probe", False):
                    # Checkout probe (BOT_CHECKOUT_PROBE=1): go
                    # through checkout and click the PayPal
                    # button, then STOP - never confirm/pay.
                    try:
                        await self.checkout_and_address(task)
                    except TwoFaRequired:
                        self.db.set_task_state(
                            task_id, TaskState.TWO_FA_WAIT)
                        await self.handle_2fa(task)
                        self.db.set_task_state(
                            task_id, TaskState.CHECKOUT)
                        await self.checkout_and_address(task)
                    kind = await self.session.kind()
                    text = await self.session.page_text()
                    self.db.log_event(
                        task_id, TaskState.CHECKOUT,
                        f"checkout probe page kind={kind} "
                        f"url={self.session.page.url} "
                        f"text={text[:400]!r}")
                    if (task.get("payment_method")
                            or "card") == "card":
                        account = self._account(task)
                        cvv = None
                        if account.get("card_cvv_enc") and self.box:
                            cvv = self.box.decrypt(
                                account["card_cvv_enc"])
                        filled = False
                        if cvv:
                            filled = await self.session.fill_by_label(
                                "Security code", cvv)
                        self.db.log_event(
                            task_id, TaskState.CHECKOUT,
                            f"probe card cvv_filled={filled} "
                            "place_order_clicked=False")
                        final = self.db.set_task_state(
                            task_id, TaskState.CANCELLED,
                            "checkout probe complete: card CVV "
                            "checked, Place order NOT clicked, "
                            "no payment attempted")
                        return final
                    clicked, popup = \
                        await self.session.click_css_popup(
                            CSS_FALLBACKS["paypal"])
                    if not clicked:
                        clicked = await self.session.click_by_names(
                            PAYPAL_NAMES)
                    if popup is not None:
                        self.db.log_event(
                            task_id, TaskState.PAYPAL_REDIRECT,
                            f"paypal popup opened url={popup.url} "
                            f"title={await popup.title()!r}")
                        await popup.close()
                    await asyncio.sleep(2.5)
                    kind = await self.session.kind()
                    text = await self.session.page_text()
                    self.db.log_event(
                        task_id, TaskState.PAYPAL_REDIRECT,
                        f"checkout probe paypal_clicked={clicked} "
                        f"kind={kind} url={self.session.page.url} "
                        f"text={text[:400]!r}")
                    final = self.db.set_task_state(
                        task_id, TaskState.CANCELLED,
                        "checkout probe complete: reached "
                        "checkout/PayPal, no payment attempted")
                    return final
                final = self.db.set_task_state(
                    task_id, TaskState.CANCELLED,
                    "dry-run complete: cart verified, no payment attempted")
                return final
            try:
                await self.checkout_and_address(task)
            except TwoFaRequired:
                self.db.set_task_state(task_id, TaskState.TWO_FA_WAIT)
                await self.handle_2fa(task)
                self.db.set_task_state(task_id, TaskState.CHECKOUT)
                await self.checkout_and_address(task)
            self.db.set_task_state(task_id, TaskState.ADDRESS)
            self.db.set_task_state(task_id, TaskState.PAYPAL_REDIRECT)
            if is_guest_task(task):
                order_number = await self.guest_confirm(task)
            elif (task.get("payment_method") or "card") == "paypal":
                order_number = await self.paypal_confirm(task)
            else:
                order_number = await self.card_confirm(task)
            self.db.set_task_state(task_id, TaskState.PAYPAL_CONFIRM)
            self.db.set_task_state(task_id, TaskState.ORDER_VERIFY)
            self._record_order(task_id, order_number, cart.total)
            final = self.db.set_task_state(task_id, TaskState.SUCCESS,
                                           f"order {order_number}")
            return final
        except NeedsManual as exc:
            await self._screenshot(task_id)
            final = self.db.set_task_state(task_id, TaskState.NEEDS_MANUAL, str(exc))
            return final
        except GuardrailStop as exc:
            await self._screenshot(task_id)
            final = self.db.set_task_state(task_id, TaskState.FAILED, str(exc))
            return final
        except Exception as exc:  # fail closed, with evidence
            await self._screenshot(task_id)
            final = self.db.set_task_state(
                task_id, TaskState.NEEDS_MANUAL,
                f"unexpected error: {type(exc).__name__}: {exc}")
            return final
        finally:
            await self._cleanup(task, failed=final is TaskState.FAILED)

    async def _cleanup(self, task: dict, failed: bool) -> None:
        if self.session:
            if self.box and task.get("account_id"):
                try:
                    state = await self.session.save_storage_state()
                    if state:
                        SessionVault(self.db, self.box).save(
                            task["account_id"], state)
                except Exception:
                    pass
            await self.session.close()
            self.session = None
        self._release_guest_profile()
        if self._account_lock is not None:
            if self._account_lock.locked():
                self._account_lock.release()
            self._account_lock = None
        if self._proxy:
            self.proxy_manager.release(self._proxy, failed=failed)
            self._proxy = None

    def _captcha_config(self, task: dict) -> tuple[str, str | None]:
        """Solver + decrypted key from the account's Chrome profile,
        falling back to dashboard settings. Key is never logged."""
        profile = (self.db.chrome_profile_for_account(task["account_id"])
                   if task.get("account_id") else None)
        solver = (profile or {}).get("captcha_solver") or "none"
        key_enc = (profile or {}).get("captcha_api_key_enc")
        if solver == "none":
            solver = self.db.get_setting("captcha_solver", "none") or "none"
            key_enc = self.db.get_setting("captcha_api_key_enc")
        api_key = None
        if key_enc and self.box:
            try:
                api_key = self.box.decrypt(key_enc)
            except ValueError:
                api_key = None
        return solver, api_key

    async def _try_solve_captcha(self, task: dict) -> bool:
        assert self.session is not None and self.session.page is not None
        solver, api_key = self._captcha_config(task)
        if solver == "none":
            return False
        found = await extract_captcha(self.session.page)
        if not found:
            self.db.log_event(
                task["id"], None,
                f"captcha solver {solver}: no widget/sitekey on page "
                "(Press & Hold / security check cannot be token-solved)")
            return False
        self.db.log_event(
            task["id"], None,
            f"captcha detected ({found['kind']}); solving via {solver}")
        try:
            token = await solve_captcha(
                solver, api_key, found["kind"], found["sitekey"],
                self.session.page.url)
        except CaptchaError as exc:
            self.db.log_event(task["id"], None,
                              f"captcha solve failed: {exc}")
            return False
        if not await inject_token(self.session.page, found["kind"], token):
            self.db.log_event(task["id"], None,
                              "captcha token injection failed")
            return False
        await asyncio.sleep(2)
        solved = await self.session.kind() is not PageKind.MANUAL
        self.db.log_event(
            task["id"], None,
            f"captcha token injected via {solver}; "
            + ("page cleared" if solved else "page still shows check"))
        return solved

    async def _fail_if_manual(self, task: dict) -> None:
        assert self.session is not None
        if await self.session.kind() is PageKind.MANUAL:
            if await self._try_solve_captcha(task):
                return
            raise NeedsManual("captcha/security check page; human needed")

    async def _screenshot(self, task_id: int) -> None:
        if self.session:
            path = Path(self.settings.log_dir) / f"task-{task_id}.png"
            saved = await self.session.screenshot(path)
            if saved:
                self.db.log_event(task_id, None, "screenshot saved", saved)

    # -- lookups ---------------------------------------------------------
    def _product(self, task: dict) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM products WHERE id=?", (task["product_id"],)).fetchone()
        return dict(row) if row else {}

    def _account(self, task: dict) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM accounts WHERE id=?", (task["account_id"],)).fetchone()
        return dict(row) if row else {}

    def _address(self, task: dict) -> Address | None:
        if not task.get("account_id"):
            return None
        row = self.db.conn.execute(
            "SELECT * FROM addresses WHERE account_id=? ORDER BY id DESC",
            (task["account_id"],)).fetchone()
        if not row:
            return None
        return Address(name=row["name"] or "", line1=row["line1"] or "",
                       line2=row["line2"] or "", city=row["city"] or "",
                       state=row["state"] or "", zip=row["zip"] or "",
                       phone=row["phone"] or "")

    def _imap_config(self, task: dict) -> ImapConfig | None:
        if not task.get("account_id"):
            return None
        row = self.db.conn.execute(
            "SELECT * FROM email_accounts WHERE account_id=? ORDER BY id DESC",
            (task["account_id"],)).fetchone()
        if not row or not row["app_password_enc"] or not self.box:
            return None
        return ImapConfig(
            host=row["imap_host"], port=row["imap_port"],
            username=row["username"],
            app_password=self.box.decrypt(row["app_password_enc"]))

    def _record_order(self, task_id: int, order_number: str,
                      total: float | None) -> None:
        self.db.conn.execute(
            "INSERT INTO orders(task_id, order_number, total, placed_at)"
            " VALUES (?, ?, ?, ?)",
            (task_id, order_number, total,
             datetime.now(timezone.utc).isoformat()))
        self.db.conn.commit()
