"""Launch the user's real Chrome for attach (CDP) mode from the dashboard.

The bot does not launch this Chrome through Playwright — it is started
as a plain OS process with a remote-debugging port and its own profile
folder, then the worker attaches over CDP. That is the closest thing
to the Tampermonkey setup (code running inside a hand-launched Chrome)
and avoids the automation-launch signals Best Buy stalls on.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"


def find_chrome() -> str | None:
    env = os.getenv("BOT_CHROME_PATH")
    if env and Path(env).exists():
        return env
    candidates: list[str] = []
    if sys.platform == "win32":
        for base in (os.getenv("PROGRAMFILES"),
                     os.getenv("PROGRAMFILES(X86)"),
                     os.getenv("LOCALAPPDATA")):
            if base:
                candidates.append(str(
                    Path(base) / "Google" / "Chrome" / "Application"
                    / "chrome.exe"))
    elif sys.platform == "darwin":
        candidates.append(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    else:
        candidates += ["google-chrome", "google-chrome-stable",
                       "chromium", "chromium-browser"]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
        found = shutil.which(candidate)
        if found:
            return found
    return None


def launch_chrome(profile_dir: Path, port: int = CDP_PORT,
                  proxy: dict | None = None) -> dict:
    """proxy: {host, port, username?, password?, scheme?} or None."""
    chrome = find_chrome()
    if not chrome:
        raise FileNotFoundError(
            "Google Chrome not found; set BOT_CHROME_PATH to chrome.exe")
    profile_dir.mkdir(parents=True, exist_ok=True)
    if cdp_port_open(port):
        return {"pid": None, "cdp_url": f"http://127.0.0.1:{port}",
                "profile_dir": str(profile_dir), "already_open": True,
                "message": "Chrome for this profile is already open; "
                           "check the taskbar / Alt+Tab for its window."}
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if proxy:
        scheme = proxy.get("scheme") or "http"
        args.append(
            f"--proxy-server={scheme}://{proxy['host']}:{proxy['port']}")
        if proxy.get("username"):
            ext_dir = _write_proxy_auth_extension(
                profile_dir, proxy["username"], proxy.get("password") or "")
            args.append(f"--load-extension={ext_dir}")
    args.append("https://www.bestbuy.com/")
    log_path = profile_dir / "chrome-launch.log"
    log_file = open(log_path, "ab")
    kwargs: dict = {"stdout": log_file, "stderr": log_file}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(args, **kwargs)
    # Verify Chrome actually came up instead of silently failing
    # (locked profile folder / port clash looked like "nothing
    # happens" live 2026-12-21).
    deadline = time.time() + 12
    while time.time() < deadline:
        if cdp_port_open(port):
            return {"pid": proc.pid,
                    "cdp_url": f"http://127.0.0.1:{port}",
                    "profile_dir": str(profile_dir),
                    "already_open": False}
        if proc.poll() is not None:
            break
        time.sleep(0.4)
    raise RuntimeError(
        "Chrome did not open within 12 seconds. Close any Chrome "
        f"window using this profile, then try Launch again. "
        f"Details: {log_path}")


def cdp_port_open(port: int, timeout: float = 0.35) -> bool:
    """True if a Chrome remote-debugging endpoint answers on this port."""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version",
                timeout=timeout) as response:
            return response.status == 200
    except Exception:
        return False


def _write_proxy_auth_extension(profile_dir: Path, username: str,
                                password: str) -> Path:
    """Tiny MV3 extension that answers proxy auth challenges.

    Chrome's --proxy-server flag cannot carry credentials, so an
    authenticated proxy needs this. Honest limit: the credentials sit
    in a plain file inside the profile folder (same trust level as the
    profile's cookies) — the folder must stay private to this machine.
    They are never logged or returned by the API.
    """
    ext_dir = profile_dir / "_proxy_auth_ext"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "manifest.json").write_text(json.dumps({
        "manifest_version": 3,
        "name": "Proxy Auth",
        "version": "1.0",
        "permissions": ["webRequest", "webRequestAuthProvider"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "background.js"},
    }), encoding="utf-8")
    (ext_dir / "background.js").write_text(
        "chrome.webRequest.onAuthRequired.addListener("
        "(details, callback) => callback({authCredentials: "
        f"{{username: {json.dumps(username)}, "
        f"password: {json.dumps(password)}}}}}), "
        "{urls: ['<all_urls>']}, ['asyncBlocking']);\n",
        encoding="utf-8")
    return ext_dir
