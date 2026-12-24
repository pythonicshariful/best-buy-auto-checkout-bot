"""Captcha token solvers: 2captcha, CapSolver, NopeCHA.

One async entry point, solve_captcha(), returns a token the worker
injects into the page. The client supplies their own solver account
and API key per Chrome profile (stored encrypted, never logged).

Honest limits: token solvers handle reCAPTCHA / hCaptcha / Turnstile
widgets. They do NOT solve Best Buy's Press & Hold (PerimeterX) or
queue/security-check pages with no widget — those still park the task
as NEEDS_MANUAL for a human.
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request

SOLVERS = ("none", "nopecha", "2captcha", "capsolver")
KINDS = ("recaptcha", "hcaptcha", "turnstile")


class CaptchaError(Exception):
    """Solver unavailable, rejected the job, or timed out."""


async def _default_http(method: str, url: str, params: dict | None = None,
                        json_body: dict | None = None) -> str:
    def _call() -> str:
        full_url = url
        if params:
            full_url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {"User-Agent": "best-buy-bot/1.0"}
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            full_url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8", "replace")

    return await asyncio.to_thread(_call)


async def _poll(fetch, timeout: float, poll_interval: float,
                solver: str) -> str:
    """fetch() -> token str when ready, None while pending."""
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        token = await fetch()
        if token:
            return token
        if asyncio.get_event_loop().time() >= deadline:
            raise CaptchaError(f"{solver}: timed out after {timeout:.0f}s")
        await asyncio.sleep(poll_interval)


async def _solve_2captcha(api_key, kind, sitekey, page_url,
                          timeout, poll_interval, http) -> str:
    methods = {"recaptcha": "userrecaptcha", "hcaptcha": "hcaptcha",
               "turnstile": "turnstile"}
    params = {"key": api_key, "method": methods[kind],
              "pageurl": page_url, "json": 1}
    if kind == "recaptcha":
        params["googlekey"] = sitekey
    else:
        params["sitekey"] = sitekey
    raw = await http("GET", "https://2captcha.com/in.php", params=params)
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if data.get("status") != 1:
        raise CaptchaError(
            f"2captcha rejected the job: {data.get('request', 'unknown')}")
    job_id = data["request"]

    async def fetch():
        raw = await http("GET", "https://2captcha.com/res.php", params={
            "key": api_key, "action": "get", "id": job_id, "json": 1})
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if data.get("status") == 1:
            return data["request"]
        if data.get("request") == "CAPCHA_NOT_READY":
            return None
        raise CaptchaError(f"2captcha failed: {data.get('request')}")

    return await _poll(fetch, timeout, poll_interval, "2captcha")


async def _solve_capsolver(api_key, kind, sitekey, page_url,
                           timeout, poll_interval, http) -> str:
    task_types = {"recaptcha": "ReCaptchaV2TaskProxyless",
                  "hcaptcha": "HCaptchaTaskProxyless",
                  "turnstile": "AntiTurnstileTaskProxyless"}
    raw = await http("POST", "https://api.capsolver.com/createTask",
                     json_body={"clientKey": api_key, "task": {
                         "type": task_types[kind],
                         "websiteURL": page_url,
                         "websiteKey": sitekey}})
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if data.get("errorId"):
        raise CaptchaError(
            f"capsolver rejected the job: {data.get('errorDescription')}")
    task_id = data.get("taskId")
    if not task_id:
        raise CaptchaError("capsolver returned no taskId")

    async def fetch():
        raw = await http("POST", "https://api.capsolver.com/getTaskResult",
                         json_body={"clientKey": api_key, "taskId": task_id})
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if data.get("errorId"):
            raise CaptchaError(
                f"capsolver failed: {data.get('errorDescription')}")
        if data.get("status") == "ready":
            solution = data.get("solution") or {}
            token = (solution.get("gRecaptchaResponse")
                     or solution.get("token"))
            if token:
                return token
            raise CaptchaError("capsolver ready but no token in solution")
        return None

    return await _poll(fetch, timeout, poll_interval, "capsolver")


async def _solve_nopecha(api_key, kind, sitekey, page_url,
                         timeout, poll_interval, http) -> str:
    types = {"recaptcha": "recaptcha2", "hcaptcha": "hcaptcha",
             "turnstile": "turnstile"}
    raw = await http("POST", "https://api.nopecha.com/", json_body={
        "key": api_key, "type": types[kind],
        "sitekey": sitekey, "url": page_url})
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if data.get("error"):
        raise CaptchaError(f"nopecha rejected the job: {data['error']}")
    job_id = data.get("data")
    if not job_id:
        raise CaptchaError("nopecha returned no job id")

    async def fetch():
        raw = await http("GET", "https://api.nopecha.com/",
                         params={"key": api_key, "id": job_id})
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if data.get("error"):
            raise CaptchaError(f"nopecha failed: {data['error']}")
        token = data.get("data")
        return token if isinstance(token, str) and token else None

    return await _poll(fetch, timeout, poll_interval, "nopecha")


_SOLVERS = {"2captcha": _solve_2captcha, "capsolver": _solve_capsolver,
            "nopecha": _solve_nopecha}


async def solve_captcha(solver: str, api_key: str | None, kind: str,
                        sitekey: str, page_url: str,
                        timeout: float = 180,
                        poll_interval: float = 5,
                        http=None) -> str:
    """Solve one widget and return its token. Raises CaptchaError."""
    solver = (solver or "none").lower()
    if solver == "none":
        raise CaptchaError("no captcha solver configured")
    if solver not in _SOLVERS:
        raise CaptchaError(f"unknown captcha solver: {solver}")
    if kind not in KINDS:
        raise CaptchaError(f"unsupported captcha kind: {kind}")
    if not api_key:
        raise CaptchaError(f"{solver} selected but no API key stored")
    if not sitekey:
        raise CaptchaError("no sitekey found on the page")
    return await _SOLVERS[solver](
        api_key, kind, sitekey, page_url, timeout, poll_interval,
        http or _default_http)


_EXTRACT_JS = """() => {
  const byClass = (cls, kind) => {
    const el = document.querySelector('.' + cls + '[data-sitekey]');
    return el ? {kind, sitekey: el.getAttribute('data-sitekey')} : null;
  };
  let found = byClass('g-recaptcha', 'recaptcha')
    || byClass('h-captcha', 'hcaptcha')
    || byClass('cf-turnstile', 'turnstile');
  if (found) return found;
  const any = document.querySelector('[data-sitekey]');
  if (any) {
    const cls = any.className || '';
    const kind = cls.includes('h-captcha') ? 'hcaptcha'
      : cls.includes('turnstile') ? 'turnstile' : 'recaptcha';
    return {kind, sitekey: any.getAttribute('data-sitekey')};
  }
  for (const frame of document.querySelectorAll('iframe[src]')) {
    const src = frame.getAttribute('src') || '';
    try {
      const url = new URL(src, location.href);
      const key = url.searchParams.get('k')
        || url.searchParams.get('sitekey');
      if (!key) continue;
      if (src.includes('recaptcha')) return {kind: 'recaptcha', sitekey: key};
      if (src.includes('hcaptcha')) return {kind: 'hcaptcha', sitekey: key};
      if (src.includes('turnstile') || src.includes('challenges.cloudflare'))
        return {kind: 'turnstile', sitekey: key};
    } catch (e) { /* keep looking */ }
  }
  return null;
}"""


async def extract_captcha(page) -> dict | None:
    """{kind, sitekey} from the page DOM, or None if no widget."""
    try:
        return await page.evaluate(_EXTRACT_JS)
    except Exception:
        return None


_INJECT_JS = """([kind, token]) => {
  const fields = {
    recaptcha: 'g-recaptcha-response',
    hcaptcha: 'h-captcha-response',
    turnstile: 'cf-turnstile-response',
  };
  const name = fields[kind];
  let el = document.querySelector(
    `textarea[name="${name}"], input[name="${name}"]`);
  if (!el) {
    el = document.createElement('textarea');
    el.name = name;
    el.style.display = 'none';
    document.body.appendChild(el);
  }
  el.value = token;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  // Fire widget callbacks when the page registered them.
  try {
    const cfg = window.___grecaptcha_cfg;
    if (cfg && cfg.clients) {
      for (const client of Object.values(cfg.clients)) {
        const walk = obj => {
          if (!obj || typeof obj !== 'object') return;
          for (const value of Object.values(obj)) {
            if (value && typeof value === 'object') {
              if (typeof value.callback === 'function') {
                try { value.callback(token); } catch (e) {}
              }
              walk(value);
            }
          }
        };
        walk(client);
      }
    }
  } catch (e) { /* token field alone may be enough */ }
  return true;
}"""


async def inject_token(page, kind: str, token: str) -> bool:
    try:
        return bool(await page.evaluate(_INJECT_JS, [kind, token]))
    except Exception:
        return False
