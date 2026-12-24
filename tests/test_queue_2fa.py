"""Queue-state + email-2FA extraction tests (no network, no accounts)."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.imap_service import (IncomingMail, extract_code, find_code,
                              is_bestbuy_sender)
from app.monitor import (QueueState, StockMonitor, StockSignal,
                         detect_queue_state, parse_wait_estimate_seconds)

NOW = datetime.now(timezone.utc)


def mail(sender, body, when, subject=""):
    return IncomingMail(sender, subject, body, when)


# --- code extraction ---------------------------------------------------

def test_extracts_8_digit_bestbuy_code():
    body = "One more step. Enter this verification code: 72341721"
    assert extract_code(body) == "72341721"


def test_extracts_6_digit_and_grouped_codes():
    assert extract_code("Your security code is 985130.") == "985130"
    assert extract_code("verification code 1234 5678") == "12345678"
    assert extract_code("code: 123-456") == "123456"


def test_hinted_code_beats_sku_and_price_numbers():
    body = "SKU 6182923 total 229900. Your verification code is 482913."
    assert extract_code(body) == "482913"


def test_ambiguous_unhinted_numbers_return_none():
    assert extract_code("111111 and 222222") is None
    assert extract_code("no numbers at all") is None
    assert extract_code("") is None


def test_sender_domain_must_be_bestbuy():
    assert is_bestbuy_sender("Best Buy <alerts@bestbuy.com>")
    assert is_bestbuy_sender("noreply@email.bestbuy.com")
    assert not is_bestbuy_sender("Best Buy <bestbuy@evil.example>")
    assert not is_bestbuy_sender("alerts@bestbuy.com.evil.example")
    assert not is_bestbuy_sender("")


def test_find_code_newest_fresh_wins():
    mails = [
        mail("alerts@bestbuy.com", "verification code 11111111",
             NOW - timedelta(minutes=2)),
        mail("alerts@bestbuy.com", "verification code 22222222", NOW),
    ]
    assert find_code(mails, since=NOW - timedelta(minutes=5)) == "22222222"


def test_find_code_rejects_old_undated_and_spoofed():
    since = NOW - timedelta(minutes=5)
    mails = [
        mail("alerts@bestbuy.com", "verification code 11111111",
             NOW - timedelta(hours=3)),
        mail("alerts@bestbuy.com", "verification code 33333333", None),
        mail("bestbuy@evil.example", "verification code 44444444", NOW),
    ]
    assert find_code(mails, since=since) is None


def test_find_code_code_in_subject():
    mails = [mail("alerts@bestbuy.com", "enter it on bestbuy.com", NOW,
                  subject="Your verification code is 87654321")]
    assert find_code(mails, since=NOW - timedelta(minutes=1)) == "87654321"


# --- queue state --------------------------------------------------------

def test_queue_waiting_state():
    text = "You're in line. Please wait... estimated wait 5 minutes"
    assert detect_queue_state(text) is QueueState.WAITING
    assert parse_wait_estimate_seconds(text) == 300


def test_queue_admitted_and_sold_out():
    assert detect_queue_state("It's your turn! Add to cart") \
        is QueueState.ADMITTED
    assert detect_queue_state("Sold out") is QueueState.SOLD_OUT


def test_queue_verify_wins_over_waiting_wording():
    text = "One more step: enter the verification code we sent you"
    assert detect_queue_state(text) is QueueState.VERIFY


def test_wait_estimate_countdown_and_absent():
    assert parse_wait_estimate_seconds("02:30 remaining") == 150
    assert parse_wait_estimate_seconds("1:02:03") == 3723
    assert parse_wait_estimate_seconds("please wait") is None


def test_monitor_returns_when_stock_appears():
    calls = {"n": 0}

    async def check():
        calls["n"] += 1
        return StockSignal(sku="6182923", in_stock=calls["n"] >= 3,
                           queue_state=QueueState.ADMITTED.value)

    monitor = StockMonitor(check, poll_seconds=0.01)
    signal = asyncio.run(monitor.run_until_stock(timeout_seconds=5))
    assert signal is not None and signal.in_stock
