"""Unit tests for scripts/guest_dryrun.py payload/summary logic."""
import importlib.util
import json
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parent.parent
          / "scripts" / "guest_dryrun.py")
_spec = importlib.util.spec_from_file_location("guest_dryrun", SCRIPT)
guest_dryrun = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guest_dryrun)


def test_payload_is_guest_dry_run_with_guard():
    payload = guest_dryrun.build_payload("delivery", "1498843")
    assert payload["checkout_mode"] == "guest"
    assert payload["dry_run"] is True
    assert payload["max_price"] is None  # dry-run: no price cap
    assert payload["sku"] == "1498843"
    assert payload["fulfillment"] == "delivery"
    assert "pickup_zip" not in payload
    guest = payload["guest"]
    assert guest["email"] == "test@example.com"
    assert guest["phone"] == "2125550100"
    assert guest["city"] == "Buffalo"
    assert guest["state"] == "NY"
    assert guest["zip"] == "14201"
    assert guest["card_expiry"] == "12/30"


def test_payload_pickup_includes_zip_and_custom_sku():
    payload = guest_dryrun.build_payload("pickup", "1234567")
    assert payload["fulfillment"] == "pickup"
    assert payload["pickup_zip"] == "14201"
    assert payload["sku"] == "1234567"


def test_summarize_pass_only_on_dry_run_complete():
    status = {
        "task": {"state": "CANCELLED"},
        "events": [{"id": 1, "message": "dry-run complete: "
                    "checkout/fulfillment/guest form walked"}],
        "order": None,
    }
    verdict, _ = guest_dryrun.summarize(status)
    assert verdict == "PASS"

    status["events"] = [{"id": 1, "message": "cancelled by user"}]
    verdict, _ = guest_dryrun.summarize(status)
    assert verdict == "BLOCKED"


def test_summarize_blocked_states_and_order():
    for state in ("NEEDS_MANUAL", "FAILED", "SUCCESS"):
        verdict, _ = guest_dryrun.summarize(
            {"task": {"state": state}, "events": [], "order": None})
        assert verdict == "BLOCKED"
    verdict, reason = guest_dryrun.summarize({
        "task": {"state": "CANCELLED"},
        "events": [{"id": 1, "message": "dry-run complete"}],
        "order": {"order_number": "123"},
    })
    assert verdict == "BLOCKED"
    assert "order" in reason


def test_redact_never_leaks_card_number():
    card = guest_dryrun.build_payload()["guest"]["card_number"]
    assert card not in guest_dryrun.redact(f"card {card} ok")
    assert card not in guest_dryrun.redact(
        json.dumps({"message": f"typed {card}"}))
