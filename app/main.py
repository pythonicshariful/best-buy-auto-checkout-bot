"""Local dashboard API (FastAPI). Binds to 127.0.0.1 only.

Run:  uvicorn app.main:app --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace

# Windows + uvicorn --reload picks SelectorEventLoop, which
# cannot spawn Playwright's driver subprocess
# (NotImplementedError, live 2026-12-22). Force Proactor.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(
        asyncio.WindowsProactorEventLoopPolicy())
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, Field

from . import __version__
from .captcha_solver import SOLVERS
from .chrome_launch import cdp_port_open, launch_chrome
from .config import Settings
from .crypto import SecretBox
from .db import Database, ReferencedError
from .engine import MultiAccountEngine, import_accounts_csv
from .login_test import test_login
from .pcrichard_selectors import MODEL_PATTERN as PCR_MODEL_PATTERN
from .pcrichard_selectors import SEARCH_URL_TEMPLATE as PCR_SEARCH_URL
from .session_import import SessionImportError, parse_session
from .session_vault import SessionVault
from .proxy_manager import parse_proxy_list
from .scheduler import TaskScheduler
from .state_machine import TaskState

STATIC_DIR = Path(__file__).parent / "static"

# Server log ring buffer shown in dashboard (operator
# 2026-12-22: logs must be visible in web dashboard).
import collections as _collections
LOG_LINES: _collections.deque = _collections.deque(maxlen=300)


class _Tee:
    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        self._stream.write(text)
        for line in str(text).splitlines():
            if line.strip():
                LOG_LINES.append(line)
                try:
                    log_path = Path("data/server.log")
                    log_path.parent.mkdir(exist_ok=True)
                    with log_path.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except Exception:
                    pass

    def flush(self):
        self._stream.flush()


if not isinstance(sys.stdout, _Tee):
    sys.stdout = _Tee(sys.stdout)


class AccountIn(BaseModel):
    email: str
    imap_host: str | None = None
    imap_username: str | None = None
    imap_app_password: str | None = None
    paypal_email: str | None = None
    paypal_password: str | None = None
    card_cvv: str | None = None
    password: str | None = None
    group_name: str = "default"
    # Which store the account belongs to.
    site: Literal["bestbuy", "pcrichard"] = "bestbuy"


class ProxyImportIn(BaseModel):
    text: str = Field(description="One proxy per line, any common format")


class ProductIn(BaseModel):
    site: Literal["bestbuy", "pcrichard"] = "bestbuy"
    url: str
    sku: str | None = None
    title: str | None = None
    max_price: float | None = None
    quantity: int = 1


class TaskIn(BaseModel):
    # Optional: defaults to the product's site; a mismatch is
    # rejected so a task can never run on the wrong store.
    site: Literal["bestbuy", "pcrichard"] | None = None
    product_id: int
    account_id: int
    dry_run: bool = True
    priority: int = 0
    payment_method: str = "card"


class ChromeProfileIn(BaseModel):
    name: str
    account_id: int | None = None
    proxy_id: int | None = None
    captcha_solver: str = "none"
    captcha_api_key: str | None = None


class ChromeProfileUpdateIn(BaseModel):
    name: str | None = None
    account_id: int | None = None
    proxy_id: int | None = None
    captcha_solver: str | None = None
    captcha_api_key: str | None = None


class MaxOpenProfilesIn(BaseModel):
    max_open_profiles: int


class AccountUpdateIn(BaseModel):
    email: str | None = None
    password: str | None = None
    group_name: str | None = None
    imap_host: str | None = None
    imap_username: str | None = None
    imap_app_password: str | None = None
    paypal_email: str | None = None
    paypal_password: str | None = None
    card_cvv: str | None = None


class AccountImportIn(BaseModel):
    text: str = Field(description="CSV: email,password,group_name")


class SessionImportIn(BaseModel):
    text: str = Field(description="Cookies: storage_state JSON, cookie "
                                  "array JSON, cookies.txt, or Cookie header")


class BatchIn(BaseModel):
    product_id: int
    group_name: str | None = None
    account_ids: list[int] | None = None
    dry_run: bool = True
    concurrency: int | None = None
    # Tabs open at once for this batch (1-20, presets 10/20).
    # None keeps the old one-browser-per-task behaviour.
    tab_count: int | None = None
    start: bool = True


class GuestDetailsIn(BaseModel):
    """Guest checkout has no saved card: full details per task.
    Stored only as one encrypted blob; card number/CVV are never
    logged and never returned by the API."""
    email: str
    first_name: str
    last_name: str
    phone: str  # required: guest Contact info section
    address_line1: str
    address_line2: str | None = None
    city: str
    state: str
    zip: str
    card_name: str | None = None
    # Pickup person defaults to the guest contact details above;
    # set these only when someone else picks up.
    pickup_first_name: str | None = None
    pickup_last_name: str | None = None
    pickup_email: str | None = None
    pickup_phone: str | None = None
    card_number: str
    card_expiry: str
    card_cvv: str


class CheckoutIn(BaseModel):
    """Site integration entry point (POST /api/checkout)."""
    # Which store to buy from. Best Buy is the default, so old
    # requests without this field behave exactly as before.
    site: Literal["bestbuy", "pcrichard"] = "bestbuy"
    product_url: str | None = None
    sku: str | None = None
    quantity: int = 1
    fulfillment: Literal["pickup", "delivery"] = "delivery"
    # Delivery speed radio on the Shipping details section
    # (live-captured); ignored for pickup.
    shipping_speed: Literal["standard", "express"] = "standard"
    pickup_zip: str | None = None
    pickup_store: str | None = None
    checkout_mode: Literal["account", "guest"] = "account"
    account_id: int | None = None
    guest: GuestDetailsIn | None = None
    # Dry-run is the safe default: walk checkout, never pay.
    dry_run: bool = True
    max_price: float | None = None
    payment_method: Literal["card", "paypal"] = "card"
    start: bool = True


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    db = Database(settings.db_path)
    # Attach mode survives dashboard restart: restore the last
    # launched profile's CDP URL if that Chrome is still open
    # (restart clearing it looked like "no window opens",
    # live 2026-12-21).
    if not settings.cdp_url:
        saved_cdp = db.get_setting("cdp_url", "")
        if saved_cdp:
            try:
                saved_port = int(saved_cdp.rsplit(":", 1)[-1].strip("/"))
            except ValueError:
                saved_port = 0
            if saved_port and cdp_port_open(saved_port):
                settings = replace(settings, cdp_url=saved_cdp)
    box = SecretBox.from_settings(settings)
    scheduler = TaskScheduler(concurrency=settings.concurrency)
    engine = MultiAccountEngine(db, settings=settings, box=box)

    app = FastAPI(title="Checkout Bot — Best Buy & P.C. Richard (local)", version=__version__)
    app.state.settings = settings
    app.state.db = db
    app.state.scheduler = scheduler
    app.state.engine = engine
    app.state.batch_jobs = set()
    app.state.running_tasks = set()

    def require_token(x_api_token: str | None = Header(default=None)) -> None:
        if settings.api_token and x_api_token != settings.api_token:
            raise HTTPException(status_code=401, detail="invalid API token")

    def encrypt_secret(value: str | None) -> str | None:
        if value is None:
            return None
        if box is None:
            raise HTTPException(
                status_code=400,
                detail="BOT_MASTER_KEY is not set; refusing to store a "
                       "plaintext secret",
            )
        return box.encrypt(value)

    def delete_row(name: str, row_id: int, delete) -> dict:
        """Shared DELETE behaviour: 404 unknown id, 409 still referenced."""
        try:
            result = delete(row_id)
        except ReferencedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(status_code=404,
                                detail=f"{name} {row_id} not found")
        return result

    def validate_profile_refs(account_id, proxy_id, solver) -> str:
        solver = (solver or "none").lower()
        if solver not in SOLVERS:
            raise HTTPException(
                status_code=400,
                detail=f"captcha_solver must be one of {', '.join(SOLVERS)}")
        if account_id is not None and not db.conn.execute(
                "SELECT 1 FROM accounts WHERE id=?",
                (account_id,)).fetchone():
            raise HTTPException(status_code=400,
                                detail=f"account {account_id} not found")
        if proxy_id is not None and db.get_proxy(proxy_id) is None:
            raise HTTPException(status_code=400,
                                detail=f"proxy {proxy_id} not found")
        return solver

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__,
                "dry_run_default": settings.dry_run_default,
                "concurrency": settings.concurrency,
                "secrets_encryption": box is not None}

    @app.post("/api/chrome/launch", dependencies=[Depends(require_token)])
    def chrome_launch() -> dict:
        """Start real Chrome (attach mode) and point the worker at it.

        No .env edit or restart needed: the running engine's settings
        are swapped to the CDP URL for subsequent tasks.
        """
        profile = settings.db_path.parent / "chrome-profile"
        try:
            result = launch_chrome(profile)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        new_settings = replace(app.state.settings,
                               cdp_url=result["cdp_url"])
        app.state.settings = new_settings
        engine.settings = new_settings
        db.set_setting("cdp_url", result["cdp_url"])
        result["message"] = (
            "Chrome launched in attach mode. Sign in to the store in "
            "that window once, then run a dry-run task.")
        return result

    @app.get("/api/settings/max-open-profiles",
             dependencies=[Depends(require_token)])
    def get_max_open_profiles() -> dict:
        return {"max_open_profiles": db.get_max_open_profiles()}

    @app.put("/api/settings/max-open-profiles",
             dependencies=[Depends(require_token)])
    def put_max_open_profiles(body: MaxOpenProfilesIn) -> dict:
        if not 1 <= body.max_open_profiles <= 50:
            raise HTTPException(
                status_code=400,
                detail="max_open_profiles must be between 1 and 50")
        return {"max_open_profiles":
                db.set_max_open_profiles(body.max_open_profiles)}

    @app.get("/api/chrome-profiles", dependencies=[Depends(require_token)])
    def list_chrome_profiles() -> list[dict]:
        return db.list_chrome_profiles()

    @app.post("/api/chrome-profiles", dependencies=[Depends(require_token)])
    def add_chrome_profile(body: ChromeProfileIn) -> dict:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400,
                                detail="profile name is required")
        solver = validate_profile_refs(body.account_id, body.proxy_id,
                                       body.captcha_solver)
        key_enc = (encrypt_secret(body.captcha_api_key)
                   if body.captcha_api_key else None)
        try:
            return db.add_chrome_profile(
                name, body.account_id, proxy_id=body.proxy_id,
                captcha_solver=solver, captcha_api_key_enc=key_enc)
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail=f"profile name already exists: {name}") from exc

    @app.put("/api/chrome-profiles/{profile_id}",
             dependencies=[Depends(require_token)])
    def update_chrome_profile(profile_id: int,
                              body: ChromeProfileUpdateIn) -> dict:
        if db.get_chrome_profile(profile_id) is None:
            raise HTTPException(status_code=404,
                                detail=f"profile {profile_id} not found")
        fields: dict = {}
        if body.name is not None:
            if not body.name.strip():
                raise HTTPException(status_code=400,
                                    detail="profile name is required")
            fields["name"] = body.name.strip()
        # account/proxy/solver are set only when sent; sending the
        # field is how the dashboard rebinds a profile.
        sent = body.model_fields_set
        solver = validate_profile_refs(
            body.account_id if "account_id" in sent else None,
            body.proxy_id if "proxy_id" in sent else None,
            body.captcha_solver)
        if "account_id" in sent:
            fields["account_id"] = body.account_id
        if "proxy_id" in sent:
            fields["proxy_id"] = body.proxy_id
        if body.captcha_solver is not None:
            fields["captcha_solver"] = solver
        if body.captcha_api_key:
            fields["captcha_api_key_enc"] = encrypt_secret(
                body.captcha_api_key)
        try:
            return db.update_chrome_profile(profile_id, **fields)
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail="profile name already exists") from exc

    @app.delete("/api/chrome-profiles/{profile_id}",
                dependencies=[Depends(require_token)])
    def delete_chrome_profile(profile_id: int) -> dict:
        result = db.delete_chrome_profile(profile_id)
        if result is None:
            raise HTTPException(status_code=404,
                                detail=f"profile {profile_id} not found")
        return result

    @app.post("/api/chrome-profiles/{profile_id}/launch",
              dependencies=[Depends(require_token)])
    def launch_chrome_profile(profile_id: int) -> dict:
        profile = db.get_chrome_profile(profile_id, internal=True)
        if profile is None:
            raise HTTPException(status_code=404,
                                detail=f"profile {profile_id} not found")
        # Enforce how many profile Chromes may be open at once.
        open_profiles = [p for p in db.list_chrome_profiles()
                         if cdp_port_open(p["port"])]
        already_open = any(p["id"] == profile_id for p in open_profiles)
        limit = db.get_max_open_profiles()
        if not already_open and len(open_profiles) >= limit:
            names = ", ".join(p["name"] for p in open_profiles)
            raise HTTPException(
                status_code=409,
                detail=f"max open profiles reached ({limit}): {names}. "
                       "Close one Chrome profile window or raise "
                       "'Max open profiles' in the dashboard.")
        proxy = None
        if profile.get("proxy_id"):
            row = db.get_proxy(profile["proxy_id"])
            if row is not None:
                password = None
                if row.get("password_enc"):
                    if box is None:
                        raise HTTPException(
                            status_code=400,
                            detail="BOT_MASTER_KEY is not set; cannot "
                                   "decrypt the profile proxy password")
                    password = box.decrypt(row["password_enc"])
                proxy = {"host": row["host"], "port": row["port"],
                         "username": row["username"],
                         "password": password}
        folder = (settings.db_path.parent / "chrome-profiles"
                  / f"profile-{profile_id}")
        try:
            result = launch_chrome(folder, port=profile["port"],
                                   proxy=proxy)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        new_settings = replace(app.state.settings,
                               cdp_url=result["cdp_url"])
        app.state.settings = new_settings
        engine.settings = new_settings
        db.set_setting("cdp_url", result["cdp_url"])
        result["message"] = (
            f"Chrome profile '{profile['name']}' launched (port "
            f"{profile['port']}"
            + (f", proxy {proxy['host']}:{proxy['port']}" if proxy else "")
            + "). Sign in to the store in that window once; "
              "dry-runs will attach to it.")
        return result

    @app.post("/api/chrome-profiles/{profile_id}/clear-cookies",
              dependencies=[Depends(require_token)])
    async def clear_profile_cookies(profile_id: int) -> dict:
        profile = db.get_chrome_profile(profile_id, internal=True)
        if profile is None:
            raise HTTPException(status_code=404,
                                detail="profile not found")
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(
                f"http://127.0.0.1:{profile['port']}")
            for ctx in browser.contexts:
                await ctx.clear_cookies()
        return {"message": f"cookies cleared for "
                           f"{profile['name']}"}

    @app.get("/api/stats", dependencies=[Depends(require_token)])
    def stats() -> dict:
        data = db.stats()
        data["running_tasks"] = scheduler.running_count
        return data

    @app.post("/api/guest/clear-cookies",
              dependencies=[Depends(require_token)])
    async def guest_clear_cookies() -> dict:
        """Next guest task clears its profile cookies first."""
        db.set_setting("guest_clear_cookies", "1")
        return {"ok": True,
                "message": "next guest task will clear cookies"}

    @app.post("/api/accounts", dependencies=[Depends(require_token)])
    def add_account(body: AccountIn) -> dict:
        try:
            account_id = db.add_account(body.email, encrypt_secret(body.password),
                                        body.group_name, site=body.site)
            if body.imap_app_password:
                db.update_account(
                    account_id,
                    imap_host=body.imap_host or "imap.gmail.com",
                    imap_username=body.imap_username or body.email,
                    imap_app_password_enc=encrypt_secret(
                        body.imap_app_password))
        except Exception as exc:  # duplicate email etc.
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"id": account_id, "email": body.email,
                "site": body.site}

    @app.get("/api/accounts", dependencies=[Depends(require_token)])
    def list_accounts() -> list[dict]:
        return db.list_accounts()  # never includes passwords

    @app.patch("/api/accounts/{account_id}",
               dependencies=[Depends(require_token)])
    def update_account(account_id: int,
                       body: AccountUpdateIn) -> dict:
        ok = db.update_account(
            account_id, email=body.email,
            password_enc=encrypt_secret(body.password)
            if body.password else None,
            group_name=body.group_name,
            imap_host=body.imap_host,
            imap_username=body.imap_username,
            imap_app_password_enc=encrypt_secret(
                body.imap_app_password)
            if body.imap_app_password else None,
            paypal_email=body.paypal_email,
            paypal_password_enc=encrypt_secret(body.paypal_password)
            if body.paypal_password else None,
            card_cvv_enc=encrypt_secret(body.card_cvv)
            if body.card_cvv else None)
        if not ok:
            raise HTTPException(status_code=404,
                                detail="account not found")
        return {"id": account_id, "updated": True}

    @app.delete("/api/accounts/{account_id}",
                dependencies=[Depends(require_token)])
    def delete_account(account_id: int) -> dict:
        return delete_row("account", account_id, db.delete_account)

    @app.post("/api/accounts/{account_id}/test-login",
              dependencies=[Depends(require_token)])
    async def account_test_login(account_id: int) -> dict:
        try:
            return await test_login(db, settings, box, account_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/{account_id}/test-otp",
              dependencies=[Depends(require_token)])
    async def account_test_otp(account_id: int) -> dict:
        """OTP check test (operator 2026-12-22): fetch newest
        Best Buy mails, log sender/date/subject + extracted
        code + all candidates to Server log."""
        from datetime import datetime, timedelta, timezone
        from .imap_service import (ImapConfig, _candidates,
                                   _fetch_recent, extract_code)
        row = db.conn.execute(
            "SELECT * FROM email_accounts WHERE account_id=? "
            "ORDER BY id DESC", (account_id,)).fetchone()
        if not row or not row["app_password_enc"] or not box:
            raise HTTPException(status_code=400,
                                detail="no IMAP configured")
        config = ImapConfig(
            host=row["imap_host"], port=row["imap_port"],
            username=row["username"],
            app_password=box.decrypt(row["app_password_enc"]))
        since = datetime.now(timezone.utc) - timedelta(days=1)
        mails = await asyncio.to_thread(_fetch_recent, config, 5, since)
        print(f"OTP test: {len(mails)} bestbuy mails", flush=True)
        result = []
        for mail in mails[-5:]:
            code = extract_code(f"{mail.subject}\n{mail.body}")
            cands = [c for _, c in _candidates(
                f"{mail.subject}\n{mail.body}")]
            print(f"OTP test mail date={mail.received_at} "
                  f"subject={mail.subject!r} extracted={code} "
                  f"candidates={cands}", flush=True)
            result.append({"date": str(mail.received_at),
                           "subject": mail.subject,
                           "extracted": code, "candidates": cands})
        return {"mails": result}

    @app.post("/api/accounts/{account_id}/import-session",
              dependencies=[Depends(require_token)])
    def account_import_session(account_id: int,
                               body: SessionImportIn) -> dict:
        exists = db.conn.execute(
            "SELECT 1 FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404,
                                detail=f"account {account_id} not found")
        if box is None:
            raise HTTPException(
                status_code=400,
                detail="BOT_MASTER_KEY is not set; refusing to store "
                       "session cookies unencrypted")
        try:
            parsed = parse_session(body.text)
        except SessionImportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # "imported" until Test login proves the session still works.
        SessionVault(db, box).save(account_id, parsed["storage_state"],
                                   status="imported")
        return {"id": account_id, "cookies": parsed["cookies"],
                "bestbuy_cookies": parsed["bestbuy_cookies"],
                "expired": parsed["expired"],
                "message": f"session imported ({parsed['bestbuy_cookies']} "
                           "Best Buy cookies); run Test login to verify"}

    @app.post("/api/proxies/import", dependencies=[Depends(require_token)])
    def import_proxies(body: ProxyImportIn) -> dict:
        proxies, errors = parse_proxy_list(body.text)
        imported = 0
        for proxy in proxies:
            db.add_proxy(proxy.host, proxy.port, proxy.username,
                         encrypt_secret(proxy.password))
            imported += 1
        return {"imported": imported, "errors": errors}

    @app.get("/api/proxies", dependencies=[Depends(require_token)])
    def list_proxies() -> list[dict]:
        return db.list_proxies()

    @app.delete("/api/proxies/{proxy_id}",
                dependencies=[Depends(require_token)])
    def delete_proxy(proxy_id: int) -> dict:
        return delete_row("proxy", proxy_id, db.delete_proxy)

    @app.post("/api/products", dependencies=[Depends(require_token)])
    def add_product(body: ProductIn) -> dict:
        product_id = db.add_product(body.url, body.sku, body.title,
                                    body.max_price, body.quantity,
                                    site=body.site)
        return {"id": product_id, "site": body.site}

    @app.get("/api/products", dependencies=[Depends(require_token)])
    def list_products() -> list[dict]:
        return db.list_products()

    @app.delete("/api/products/{product_id}",
                dependencies=[Depends(require_token)])
    def delete_product(product_id: int) -> dict:
        return delete_row("product", product_id, db.delete_product)

    @app.post("/api/tasks", dependencies=[Depends(require_token)])
    def create_task(body: TaskIn) -> dict:
        if db.has_successful_order(body.account_id, body.product_id):
            raise HTTPException(
                status_code=409,
                detail="this account already has a successful order for "
                       "this product (duplicate-order guard)",
            )
        product_row = db.conn.execute(
            "SELECT site FROM products WHERE id=?",
            (body.product_id,)).fetchone()
        product_site = (product_row["site"] if product_row
                        else "bestbuy") or "bestbuy"
        if body.site is not None and body.site != product_site:
            raise HTTPException(
                status_code=400,
                detail=f"site {body.site} does not match the "
                       f"product's site {product_site}")
        task_id = db.create_task(body.product_id, body.account_id,
                                 dry_run=body.dry_run, priority=body.priority,
                                 payment_method=body.payment_method,
                                 site=product_site)
        return {"id": task_id, "state": TaskState.CREATED.value,
                "site": product_site, "dry_run": body.dry_run}

    @app.get("/api/tasks", dependencies=[Depends(require_token)])
    def list_tasks() -> list[dict]:
        return db.list_tasks()

    @app.delete("/api/tasks/{task_id}", dependencies=[Depends(require_token)])
    def delete_task(task_id: int) -> dict:
        result = delete_row("task", task_id, db.delete_task)
        scheduler.cancel(task_id)  # stop it if it was running
        return result

    @app.post("/api/tasks/{task_id}/run",
              dependencies=[Depends(require_token)])
    async def run_task(task_id: int) -> dict:
        import asyncio

        task = db.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404,
                                detail=f"task {task_id} not found")
        if task["state"] != TaskState.CREATED.value:
            raise HTTPException(
                status_code=409,
                detail=f"task {task_id} is {task['state']}; only CREATED "
                       "tasks can be run (create a new task to retry)")
        if task_id in app.state.running_tasks:
            raise HTTPException(status_code=409,
                                detail=f"task {task_id} is already running")
        app.state.running_tasks.add(task_id)

        async def _job() -> None:
            try:
                await engine.run_task(task_id)
            finally:
                app.state.running_tasks.discard(task_id)

        job = asyncio.create_task(_job())
        app.state.batch_jobs.add(job)
        job.add_done_callback(app.state.batch_jobs.discard)
        return {"id": task_id, "started": True,
                "dry_run": bool(task["dry_run"]),
                "message": f"task {task_id} started"
                           + (" (dry-run: no payment)" if task["dry_run"]
                              else " (LIVE)")}

    @app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(require_token)])
    def cancel_task(task_id: int) -> dict:
        scheduler.cancel(task_id)
        try:
            state = db.set_task_state(task_id, TaskState.CANCELLED, "cancelled by user")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"id": task_id, "state": state.value}


    @app.post("/api/checkout", dependencies=[Depends(require_token)])
    async def create_checkout(body: CheckoutIn) -> dict:
        """Create (and by default start) one checkout task.

        Account mode uses the account's saved card + CVV from the
        dashboard. Guest mode requires full guest/card details,
        stored encrypted. dry_run defaults to TRUE; a live run
        (dry_run=false) requires max_price as a guard.
        """
        if not body.product_url and not body.sku:
            raise HTTPException(
                status_code=400,
                detail="product_url or sku is required")
        if not 1 <= body.quantity <= 10:
            raise HTTPException(status_code=400,
                                detail="quantity must be 1-10")
        if body.site == "pcrichard" and body.payment_method == "paypal":
            raise HTTPException(
                status_code=400,
                detail="PayPal is not supported for P.C. Richard "
                       "checkout; use payment_method card")
        if body.product_url:
            url = body.product_url.strip()
            domain = ("pcrichard.com" if body.site == "pcrichard"
                      else "bestbuy.com")
            if domain not in url:
                raise HTTPException(
                    status_code=400,
                    detail=f"product_url must be a {domain} link "
                           f"for site {body.site}")
        elif body.site == "pcrichard":
            # P.C. Richard identifies products by model number
            # (letters + digits), not a numeric SKU.
            model = str(body.sku).strip()
            if not PCR_MODEL_PATTERN.match(model):
                raise HTTPException(
                    status_code=400,
                    detail="sku must be a P.C. Richard model number "
                           "(letters, digits, dash, dot or underscore)")
            # Model search entry point; the worker clicks the
            # result matching the model. Search path is pending
            # live capture (see app/pcrichard_selectors.py).
            url = PCR_SEARCH_URL.format(model=model)
        else:
            sku = str(body.sku).strip()
            if not sku.isdigit():
                raise HTTPException(status_code=400,
                                    detail="sku must be numeric")
            # Slug-less Best Buy product URL form; live capture
            # should confirm it resolves for every SKU.
            url = f"https://www.bestbuy.com/site/-/{sku}.p"
        if not body.dry_run and body.max_price is None:
            raise HTTPException(
                status_code=400,
                detail="max_price is required when dry_run is false")
        warnings = []
        if body.site == "pcrichard" and body.shipping_speed == "express":
            warnings.append(
                "shipping_speed is a Best Buy option and is "
                "ignored for P.C. Richard; the delivery option "
                "shown at checkout will be used")
        if body.fulfillment == "pickup" and not (
                body.pickup_zip or body.pickup_store):
            warnings.append(
                "pickup without pickup_zip/pickup_store: the "
                "store already selected on the page will be used")
        guest_enc = None
        if body.guest is not None and body.checkout_mode == "account":
            # Optional card fallback if the account has no saved
            # card at payment (P.C. Richard saved cards are
            # unverified). Same encrypted storage as guest mode.
            if box is None:
                raise HTTPException(
                    status_code=400,
                    detail="BOT_MASTER_KEY is not set; refusing to "
                           "store card details unencrypted")
            guest_enc = box.encrypt(
                json.dumps(body.guest.model_dump()))
        if body.checkout_mode == "account":
            if body.account_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="account_id is required for account checkout")
            exists = db.conn.execute(
                "SELECT site FROM accounts WHERE id=?",
                (body.account_id,)).fetchone()
            if not exists:
                raise HTTPException(
                    status_code=400,
                    detail=f"account {body.account_id} not found")
            account_site = exists["site"] or "bestbuy"
            if account_site != body.site:
                raise HTTPException(
                    status_code=400,
                    detail=f"account {body.account_id} is a "
                           f"{account_site} account, not {body.site}; "
                           "add the account under the right site")
        else:
            if body.guest is None:
                raise HTTPException(
                    status_code=400,
                    detail="guest details (including card) are "
                           "required for guest checkout")
            if box is None:
                raise HTTPException(
                    status_code=400,
                    detail="BOT_MASTER_KEY is not set; refusing to "
                           "store guest card details unencrypted")
            guest_enc = box.encrypt(
                json.dumps(body.guest.model_dump()))
        product_id = db.add_product(url, body.sku, None,
                                    body.max_price, body.quantity,
                                    site=body.site)
        task_id = db.create_task(
            product_id,
            body.account_id if body.checkout_mode == "account" else None,
            dry_run=body.dry_run, payment_method=body.payment_method,
            checkout_mode=body.checkout_mode,
            fulfillment=body.fulfillment,
            pickup_zip=body.pickup_zip,
            pickup_store=body.pickup_store,
            guest_details_enc=guest_enc,
            shipping_speed=body.shipping_speed, site=body.site)
        started = False
        if body.start:
            app.state.running_tasks.add(task_id)
            async def _job() -> None:
                try:
                    await engine.run_task(task_id)
                finally:
                    app.state.running_tasks.discard(task_id)
            job = asyncio.create_task(_job())
            app.state.batch_jobs.add(job)
            job.add_done_callback(app.state.batch_jobs.discard)
            started = True
        return {"task_id": task_id, "state": TaskState.CREATED.value,
                "site": body.site,
                "checkout_mode": body.checkout_mode,
                "fulfillment": body.fulfillment,
                "shipping_speed": body.shipping_speed,
                "dry_run": body.dry_run, "started": started,
                "warnings": warnings,
                "status_url": f"/api/checkout/{task_id}"}

    @app.get("/api/checkout/{task_id}",
             dependencies=[Depends(require_token)])
    def checkout_status(task_id: int) -> dict:
        task = db.get_task(task_id)  # guest blob stripped
        if task is None:
            raise HTTPException(status_code=404,
                                detail=f"task {task_id} not found")
        order = db.conn.execute(
            "SELECT order_number, total, status, placed_at FROM orders"
            " WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchone()
        return {"task": task,
                "events": db.list_events(task_id=task_id),
                "order": dict(order) if order else None}

    @app.get("/api/events", dependencies=[Depends(require_token)])
    def list_events(task_id: int | None = None) -> list[dict]:
        return db.list_events(task_id=task_id)

    @app.get("/api/logs", dependencies=[Depends(require_token)])
    def server_logs() -> dict:
        lines = list(LOG_LINES)
        try:
            file_lines = Path("data/server.log").read_text(
                encoding="utf-8", errors="ignore").splitlines()
            if len(file_lines) > len(lines):
                lines = file_lines[-300:]
        except Exception:
            pass
        return {"lines": lines}

    @app.delete("/api/logs", dependencies=[Depends(require_token)])
    def clear_logs() -> dict:
        # Clear old logs (operator 2026-12-23): events
        # table + server.log file + in-memory buffer.
        cur = db.conn.execute("DELETE FROM events")
        db.conn.commit()
        LOG_LINES.clear()
        try:
            Path("data/server.log").write_text("", encoding="utf-8")
        except Exception:
            pass
        return {"deleted_events": cur.rowcount}

    @app.post("/api/accounts/import", dependencies=[Depends(require_token)])
    def import_accounts(body: AccountImportIn) -> dict:
        result = import_accounts_csv(db, box, body.text)
        return {"created": result.created, "updated": result.updated,
                "errors": result.errors}

    @app.post("/api/batches", dependencies=[Depends(require_token)])
    async def create_batch(body: BatchIn) -> dict:
        import asyncio

        account_ids = db.account_ids(group_name=body.group_name,
                                     ids=body.account_ids)
        if not account_ids:
            raise HTTPException(status_code=400,
                                detail="no active accounts matched")
        plan = engine.plan_batch(body.product_id, account_ids,
                                 dry_run=body.dry_run,
                                 concurrency=body.concurrency,
                                 tab_count=body.tab_count)
        if body.start and plan.task_ids:
            job = asyncio.create_task(
                engine.run_batch(plan, concurrency=body.concurrency,
                                 tab_count=body.tab_count))
            app.state.batch_jobs.add(job)
            job.add_done_callback(app.state.batch_jobs.discard)
        return {"batch_id": plan.batch_id, "tasks": len(plan.task_ids),
                "skipped_duplicate_accounts": plan.skipped_duplicate,
                "dry_run": body.dry_run, "started": body.start,
                "tab_count": body.tab_count}

    @app.get("/api/batches/{batch_id}", dependencies=[Depends(require_token)])
    def batch_status(batch_id: int) -> dict:
        summary = db.batch_summary(batch_id)
        if summary is None:
            raise HTTPException(status_code=404, detail="batch not found")
        summary["tab_pool"] = engine.tab_pool_stats()
        return summary

    @app.post("/api/kill-switch", dependencies=[Depends(require_token)])
    def kill_switch() -> dict:
        return {"cancelled": scheduler.kill_all() + engine.kill_all()}

    @app.get("/")
    def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
