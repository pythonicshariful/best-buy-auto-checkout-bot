"""Standalone login test for one stored account.

Opens the Best Buy sign-in page in the bot's own browser context,
fills the stored email/password, submits once, and reports what
happened — success (session saved to the vault), 2FA required,
captcha/security check, or still on the sign-in page. It never adds
anything to a cart and never starts a checkout.

This exists because a checkout task only meets the sign-in page late
(at checkout), so "does this account log in?" needs its own safe test.
"""
from __future__ import annotations

import asyncio
import re

from .browser_session import BrowserSession
from .config import Settings
from .crypto import SecretBox
from .db import Database
from .selectors import CSS_FALLBACKS, PageKind
from .session_vault import SessionVault

ERROR_PATTERNS = [
    r"incorrect", r"invalid", r"doesn'?t match", r"not recognized",
    r"try again", r"locked", r"suspended", r"too many attempts",
]


def _first_proxy(db: Database, box: SecretBox | None) -> dict | None:
    row = db.conn.execute(
        "SELECT * FROM proxies ORDER BY id LIMIT 1").fetchone()
    if not row:
        return None
    proxy: dict = {"server": f"http://{row['host']}:{row['port']}"}
    if row["username"]:
        proxy["username"] = row["username"]
    if row["password_enc"] and box:
        proxy["password"] = box.decrypt(row["password_enc"])
    return proxy


async def test_login(db: Database, settings: Settings,
                     box: SecretBox | None, account_id: int,
                     session_factory=None,
                     poll_attempts: int = 8,
                     poll_delay: float = 2.0) -> dict:
    """Returns {ok, status, message}. Raises LookupError for a missing
    account and ValueError when no password is stored."""
    row = db.conn.execute(
        "SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not row:
        raise LookupError(f"account {account_id} not found")
    account = dict(row)
    if box is None:
        raise ValueError("BOT_MASTER_KEY is not set; cannot decrypt the "
                         "stored password/session")
    storage_state = SessionVault(db, box).load(account_id)
    password = (box.decrypt(account["password_enc"])
                if account.get("password_enc") else None)
    if not password and not storage_state:
        raise ValueError(
            "no password or imported session stored for this account; "
            "add a password or import cookies first")

    factory = session_factory or (
        lambda: BrowserSession(
            headless=settings.headless,
            proxy=_first_proxy(db, box),
            storage_state=storage_state,
            default_timeout_ms=settings.step_timeout_seconds * 1000,
            channel=settings.browser_channel))
    session = factory()

    def result(ok: bool, status: str, message: str) -> dict:
        return {"ok": ok, "status": status, "message": message,
                "account_id": account_id}

    try:
        await session.start()
        await session.goto(settings.signin_url)
        await asyncio.sleep(poll_delay)
        kind = await session.kind()

        if kind is PageKind.MANUAL:
            return result(False, "manual_check",
                          "Best Buy showed a captcha/security check before "
                          "sign-in; login was not attempted")
        if kind is not PageKind.SIGNIN and storage_state:
            # Saved/imported session still works; page redirected away.
            SessionVault(db, box).save(account_id, storage_state)
            return result(True, "session_valid",
                          "saved session is still logged in; no password "
                          "entry was needed")
        if kind is not PageKind.SIGNIN:
            return result(False, "unknown_page",
                          f"sign-in page did not load as expected "
                          f"(detected: {kind.value}); selectors may need "
                          "updating")
        if not password:
            SessionVault(db, box).mark_expired(account_id)
            return result(False, "session_expired",
                          "imported session is no longer logged in and "
                          "no password is stored; import fresh cookies "
                          "or add the account with a password")

        filled_email = await session.fill_first(
            CSS_FALLBACKS["email"], account["email"])
        filled_password = await session.fill_first(
            CSS_FALLBACKS["password"], password)
        if not (filled_email and filled_password):
            return result(False, "form_not_recognised",
                          "sign-in form fields were not found; selectors "
                          "may need updating")
        clicked = await session.click_by_names([r"sign in", r"log in"])
        if not clicked:
            return result(False, "button_not_found",
                          "sign-in button was not found; selectors may "
                          "need updating")

        for _ in range(poll_attempts):
            await asyncio.sleep(poll_delay)
            kind = await session.kind()
            if kind is PageKind.TWO_FA:
                return result(False, "two_fa_required",
                              "password accepted, but Best Buy asks for a "
                              "verification code (2FA); configure IMAP for "
                              "this account or complete it manually")
            if kind is PageKind.MANUAL:
                return result(False, "manual_check",
                              "Best Buy showed a captcha/security check "
                              "after sign-in; complete it manually once, "
                              "then test again")
            if kind is not PageKind.SIGNIN:
                state = await session.save_storage_state()
                if state:
                    SessionVault(db, box).save(account_id, state)
                return result(True, "success",
                              "login succeeded; session saved for future "
                              "tasks")

        text = (await session.page_text()).lower()
        hint = ""
        for pattern in ERROR_PATTERNS:
            match = re.search(r".{0,60}" + pattern + r".{0,60}", text)
            if match:
                hint = f" Page says: \"{match.group(0).strip()}\""
                break
        SessionVault(db, box).mark_expired(account_id)
        return result(False, "failed",
                      "still on the sign-in page after submitting; the "
                      "password may be wrong or Best Buy rejected the "
                      f"attempt.{hint}")
    except Exception as exc:  # network, browser launch, timeouts
        return result(False, "error", f"login test could not run: {exc}")
    finally:
        try:
            await session.close()
        except Exception:
            pass
