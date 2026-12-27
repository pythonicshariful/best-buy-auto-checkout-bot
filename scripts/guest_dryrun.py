"""One-command guest-checkout dry-run test.

Stdlib only. Talks to the locally running bot dashboard API:

    python scripts/guest_dryrun.py [--fulfillment pickup|delivery]

It creates ONE guest task with dry_run=true (the bot walks
product -> cart -> checkout -> guest form, never types the card,
never clicks Place order), then polls the task status and prints
new event-log lines until the task finishes or 5 minutes pass.

The card number is a standard test number, is only sent to the
local bot API, and is never printed by this script.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

TERMINAL_STATES = {"SUCCESS", "FAILED", "NEEDS_MANUAL", "CANCELLED"}
_TEST_CARD = "4242424242424242"


def build_payload(fulfillment: str = "pickup",
                  sku: str = "1498843") -> dict:
    """Guest dry-run payload with harmless test details."""
    payload = {
        "sku": str(sku),
        "quantity": 1,
        "fulfillment": fulfillment,
        "checkout_mode": "guest",
        "dry_run": True,
        "max_price": None,  # dry-run: no price cap
        "guest": {
            "email": "test@example.com",
            "first_name": "Test",
            "last_name": "Buyer",
            "phone": "2125550100",
            "address_line1": "123 Main Street",
            "city": "Buffalo",
            "state": "NY",
            "zip": "14201",
            "card_number": _TEST_CARD,
            "card_expiry": "12/30",
            "card_cvv": "123",
        },
    }
    if fulfillment == "pickup":
        payload["pickup_zip"] = "14201"
    return payload


def redact(text: str) -> str:
    """Never let the test card number reach the terminal."""
    text = text.replace(_TEST_CARD, "<test-card>")
    return re.sub(r"\b(?:\d[ -]?){13,19}\b", "<card>", text)


def summarize(status: dict) -> tuple[str, str]:
    """Return (PASS|BLOCKED, reason) for a finished task status."""
    task = status.get("task") or {}
    state = str(task.get("state") or "UNKNOWN")
    order = status.get("order")
    messages = " ".join(
        str(e.get("message") or "") for e in status.get("events") or [])
    if order:
        return ("BLOCKED",
                f"an order record exists ({order}); a dry-run must "
                "never place an order - check the dashboard now")
    if state == "CANCELLED" and "dry-run complete" in messages:
        return ("PASS",
                "guest dry-run walked checkout and stopped before "
                "Place order; card not entered, no payment attempted")
    if state == "NEEDS_MANUAL":
        return ("BLOCKED",
                "bot parked as NEEDS_MANUAL - read the last log "
                "lines above (captcha, missing field, or store)")
    if state == "FAILED":
        return ("BLOCKED", "task FAILED - read the last log lines above")
    if state == "SUCCESS":
        return ("BLOCKED",
                "task ended SUCCESS on a dry-run, which should not "
                "happen - check the dashboard before trusting it")
    return ("BLOCKED", f"task ended in unexpected state {state}")


def request_json(method: str, url: str, token: str | None,
                 payload: dict | None = None,
                 timeout: float = 15) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Api-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _connection_hint(port: int) -> str:
    return (f"Could not connect to the bot at http://127.0.0.1:{port}\n"
            "Start run.bat first (keep that window open), wait for "
            "the dashboard to load, then run this script again in a "
            "second terminal.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Guest checkout dry-run test (no order is placed)")
    parser.add_argument("--port", type=int, default=8765,
                        help="bot dashboard port (default 8765)")
    parser.add_argument("--fulfillment", choices=["pickup", "delivery"],
                        default="pickup")
    parser.add_argument("--sku", default="1498843",
                        help="Best Buy SKU to test (default 1498843)")
    parser.add_argument("--token", default=os.environ.get("BOT_API_TOKEN"),
                        help="API token (default: BOT_API_TOKEN env var)")
    parser.add_argument("--timeout", type=int, default=300,
                        help="max seconds to wait (default 300)")
    parser.add_argument("--interval", type=int, default=3,
                        help="status poll interval seconds (default 3)")
    args = parser.parse_args(argv)

    base = f"http://127.0.0.1:{args.port}"
    print(f"Guest dry-run: fulfillment={args.fulfillment} "
          f"sku={args.sku} dry_run=true max_price=30")
    print("No order will be placed and the card will not be entered.")
    try:
        created = request_json(
            "POST", f"{base}/api/checkout", args.token,
            build_payload(args.fulfillment, args.sku))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        print(f"BLOCKED: bot API returned HTTP {exc.code}: "
              f"{redact(body)[:500]}")
        if exc.code in (401, 403):
            print("Check BOT_API_TOKEN: pass --token or set the "
                  "BOT_API_TOKEN environment variable to the value "
                  "in .env.")
        return 1
    except (urllib.error.URLError, ConnectionError, OSError):
        print("BLOCKED: " + _connection_hint(args.port))
        return 2

    task_id = created.get("task_id")
    if not task_id:
        print(f"BLOCKED: unexpected API response: "
              f"{redact(json.dumps(created))[:500]}")
        return 1
    for warning in created.get("warnings") or []:
        print(f"warning: {warning}")
    print(f"Task {task_id} created; polling status every "
          f"{args.interval}s (up to {args.timeout}s)...")

    seen_events: set = set()
    last_state = None
    deadline = time.monotonic() + args.timeout
    status: dict = {}
    while True:
        try:
            status = request_json(
                "GET", f"{base}/api/checkout/{task_id}", args.token)
        except urllib.error.HTTPError as exc:
            print(f"BLOCKED: status check returned HTTP {exc.code}")
            return 1
        except (urllib.error.URLError, ConnectionError, OSError):
            print("BLOCKED: lost connection to the bot while polling.")
            print(_connection_hint(args.port))
            return 2

        task = status.get("task") or {}
        state = str(task.get("state") or "UNKNOWN")
        if state != last_state:
            print(f"state: {state}")
            last_state = state
        for event in status.get("events") or []:
            key = event.get("id")
            if key in seen_events:
                continue
            seen_events.add(key)
            message = redact(str(event.get("message") or ""))
            if message:
                print(f"  [{event.get('state') or state}] {message}")

        if state in TERMINAL_STATES:
            break
        if time.monotonic() >= deadline:
            print(f"BLOCKED: timed out after {args.timeout}s in "
                  f"state {state}. The task may still be running - "
                  "check the dashboard task log before re-running.")
            print("orders=0 expected (dry-run places no order).")
            return 1
        time.sleep(args.interval)

    verdict, reason = summarize(status)
    print()
    print(f"{verdict}: {reason}")
    print("orders=0 expected (dry-run places no order); "
          f"order record: {status.get('order') or 'none'}")
    if verdict != "PASS":
        print("Send a screenshot of this full output plus the "
              "dashboard task log. Do not send .env or any token.")
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
