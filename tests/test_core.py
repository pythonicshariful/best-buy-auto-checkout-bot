import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from app.address import Address, compare_addresses
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.imap_service import IncomingMail, extract_code, find_code
from app.proxy_manager import ProxyManager, parse_proxy_line, parse_proxy_list
from app.session_vault import SessionVault
from app.state_machine import InvalidTransition, TaskState, can_transition, transition
from app.worker import CartSnapshot, GuardrailStop, verify_cart


def test_state_machine_forward_path():
    state = TaskState.CREATED
    for target in [TaskState.PROXY_ASSIGNED, TaskState.SESSION_RESTORED,
                   TaskState.LOGIN_CHECK, TaskState.QUEUE_WAIT,
                   TaskState.ADD_TO_CART, TaskState.CART_VERIFY,
                   TaskState.CHECKOUT, TaskState.ADDRESS,
                   TaskState.PAYPAL_REDIRECT, TaskState.PAYPAL_CONFIRM,
                   TaskState.ORDER_VERIFY, TaskState.SUCCESS]:
        state = transition(state, target)
    assert state is TaskState.SUCCESS
    assert not can_transition(TaskState.SUCCESS, TaskState.FAILED)


def test_state_machine_rejects_skip():
    with pytest.raises(InvalidTransition):
        transition(TaskState.CREATED, TaskState.PAYPAL_CONFIRM)


def test_proxy_formats():
    p = parse_proxy_line("1.2.3.4:8080")
    assert (p.host, p.port, p.username) == ("1.2.3.4", 8080, None)
    p = parse_proxy_line("1.2.3.4:8080:user:pass")
    assert (p.username, p.password) == ("user", "pass")
    p = parse_proxy_line("user:pass@proxy.example.com:3128")
    assert (p.host, p.port, p.username) == ("proxy.example.com", 3128, "user")
    p = parse_proxy_line("socks5://user:pass@proxy.example.com:1080")
    assert p.scheme == "socks5"
    proxies, errors = parse_proxy_list("1.2.3.4:8080\nnot-a-proxy\n# comment\n")
    assert len(proxies) == 1 and len(errors) == 1


def test_proxy_sticky_lease_and_cooldown():
    proxies, _ = parse_proxy_list("1.1.1.1:80\n2.2.2.2:80")
    manager = ProxyManager(proxies)
    first = manager.acquire(task_id=1)
    second = manager.acquire(task_id=2)
    assert first is not None and second is not None and first.key != second.key
    assert manager.acquire(task_id=3) is None
    manager.release(first, failed=True)
    assert manager.acquire(task_id=3) is None  # cooldown
    manager.release(second)
    assert manager.acquire(task_id=3) is not None


def test_extract_code_prefers_hinted_number():
    body = "Order total 123456 cents. Your verification code is 482913."
    assert extract_code(body) == "482913"
    assert extract_code("no code here") is None


def test_find_code_ignores_old_and_other_senders():
    now = datetime.now(timezone.utc)
    mails = [
        IncomingMail("alerts@bestbuy.com", "Your code",
                     "verification code 111111", now - timedelta(hours=2)),
        IncomingMail("spam@example.com", "code", "verification code 222222", now),
        IncomingMail("alerts@bestbuy.com", "Your code",
                     "verification code 333333", now),
    ]
    assert find_code(mails, since=now - timedelta(minutes=5)) == "333333"


def test_address_compare():
    entered = Address(name="A", line1="123 Main Street", line2="Suite B",
                      city="Buffalo", state="NY", zip="14201")
    assert compare_addresses(entered, "123 Main St Suite B, Buffalo, NY 14201") in ("match", "minor")
    assert compare_addresses(entered, "999 Other St, Buffalo, NY 14201") == "major"
    assert compare_addresses(entered, "123 Main St, Buffalo, NY 99999") == "major"


def test_cart_guardrails():
    verify_cart(CartSnapshot("123", 1, 99.0), "123", 1, 100.0)
    with pytest.raises(GuardrailStop):
        verify_cart(CartSnapshot("999", 1, 99.0), "123", 1, 100.0)
    with pytest.raises(GuardrailStop):
        verify_cart(CartSnapshot("123", 1, 150.0), "123", 1, 100.0)
    with pytest.raises(GuardrailStop):
        verify_cart(CartSnapshot("123", 1, None), "123", 1, 100.0)


def test_db_task_lifecycle_and_session_vault(tmp_path):
    db = Database(tmp_path / "bot.db")
    box = SecretBox(generate_key())
    account_id = db.add_account("a@example.com", box.encrypt("pw"))
    product_id = db.add_product("https://example.com/p", "123", "Item", 100.0)
    task_id = db.create_task(product_id, account_id, dry_run=True)
    db.set_task_state(task_id, TaskState.PROXY_ASSIGNED)
    assert db.get_task(task_id)["state"] == "PROXY_ASSIGNED"
    assert db.stats()["accounts"] == 1
    assert "password_enc" not in db.list_accounts()[0]

    vault = SessionVault(db, box)
    vault.save(account_id, {"cookies": [{"name": "x", "value": "y"}]})
    assert vault.load(account_id)["cookies"][0]["value"] == "y"
    db.close()
