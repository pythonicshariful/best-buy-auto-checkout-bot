"""Import a logged-in session (cookies) for an account.

Lets an account run without a stored password: the user exports
cookies from a browser where they are already signed in and pastes
them into the dashboard. Accepted formats:

1. Playwright storage_state JSON: {"cookies": [...], "origins": [...]}
2. Cookie array JSON (e.g. Cookie-Editor export): [{name, value, ...}]
3. Netscape cookies.txt (tab-separated, curl/yt-dlp style)
4. Raw Cookie header: "name=value; name2=value2" (domain defaults to
   .bestbuy.com)

Cookies are full account credentials. They are stored only encrypted
(SessionVault) and must never be logged or returned by the API.
"""
from __future__ import annotations

import json
import time

DEFAULT_DOMAIN = ".bestbuy.com"
_SAMESITE = {"strict": "Strict", "lax": "Lax", "none": "None",
             "no_restriction": "None", "unspecified": "Lax"}


class SessionImportError(ValueError):
    pass


def _normalize_cookie(raw: dict) -> dict | None:
    name = str(raw.get("name") or "").strip()
    value = raw.get("value")
    if not name or value is None:
        return None
    domain = str(raw.get("domain") or DEFAULT_DOMAIN).strip()
    expires = raw.get("expires", raw.get("expirationDate", -1))
    try:
        expires = float(expires)
    except (TypeError, ValueError):
        expires = -1
    same_site = _SAMESITE.get(str(raw.get("sameSite") or "").lower(), "Lax")
    return {
        "name": name,
        "value": str(value),
        "domain": domain,
        "path": str(raw.get("path") or "/"),
        "expires": expires,
        "httpOnly": bool(raw.get("httpOnly", False)),
        "secure": bool(raw.get("secure", True)),
        "sameSite": same_site,
    }


def _parse_netscape(text: str) -> list[dict]:
    cookies = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        http_only = line.startswith("#HttpOnly_")
        if http_only:
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain, _flag, path, secure, expiry, name, value = parts[:7]
        cookies.append({
            "name": name, "value": value, "domain": domain, "path": path,
            "expires": expiry, "httpOnly": http_only,
            "secure": secure.upper() == "TRUE",
        })
    return cookies


def _parse_header(text: str) -> list[dict]:
    cookies = []
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        cookies.append({"name": name.strip(), "value": value.strip(),
                        "domain": DEFAULT_DOMAIN, "path": "/"})
    return cookies


def parse_session(text: str) -> dict:
    """Parse pasted cookies into a Playwright storage_state dict.

    Returns {"storage_state", "cookies", "bestbuy_cookies", "expired"}.
    Raises SessionImportError when nothing usable is found.
    """
    text = (text or "").strip()
    if not text:
        raise SessionImportError("no cookies pasted")

    origins: list = []
    raw_cookies: list[dict] = []
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SessionImportError(f"invalid JSON: {exc}") from exc
        if isinstance(data, dict):
            raw_cookies = data.get("cookies") or []
            origins = data.get("origins") or []
        elif isinstance(data, list):
            raw_cookies = data
        if not raw_cookies:
            raise SessionImportError(
                "JSON contained no cookies; paste a storage_state or a "
                "cookie array export")
    elif "\t" in text:
        raw_cookies = _parse_netscape(text)
    else:
        raw_cookies = _parse_header(text)

    cookies = [c for c in (_normalize_cookie(r) for r in raw_cookies) if c]
    if not cookies:
        raise SessionImportError(
            "no usable cookies found; paste JSON, cookies.txt, or a "
            "Cookie header")

    now = time.time()
    expired = sum(1 for c in cookies if 0 < c["expires"] < now)
    bestbuy = sum(1 for c in cookies if "bestbuy" in c["domain"].lower())
    if bestbuy == 0:
        raise SessionImportError(
            "none of the cookies belong to bestbuy.com; export cookies "
            "while on bestbuy.com, signed in")

    return {
        "storage_state": {"cookies": cookies, "origins": origins},
        "cookies": len(cookies),
        "bestbuy_cookies": bestbuy,
        "expired": expired,
    }
