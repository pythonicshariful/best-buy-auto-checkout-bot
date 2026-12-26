import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import SecretBox, generate_key
from app.db import Database
from app.login_test import test_login as run_test_login
from app.main import create_app
from app.selectors import PageKind


def make_client(tmp_path):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    return TestClient(create_app(settings))


def test_test_login_unknown_account_404(tmp_path):
    client = make_client(tmp_path)
    assert client.post("/api/accounts/9999/test-login").status_code == 404


def test_test_login_without_password_400(tmp_path):
    client = make_client(tmp_path)
    account_id = client.post(
        "/api/accounts", json={"email": "a@example.com"}).json()["id"]
    response = client.post(f"/api/accounts/{account_id}/test-login")
    assert response.status_code == 400
    assert "no password" in response.json()["detail"]


class FakeSession:
    """Sign-in page that accepts the login (or asks for 2FA)."""

    def __init__(self, after_submit=PageKind.PRODUCT):
        self.after_submit = after_submit
        self.submitted = False
        self.filled = {}

    async def start(self):
        pass

    async def close(self):
        pass

    async def goto(self, url, **kwargs):
        self.url = url

    async def kind(self):
        return self.after_submit if self.submitted else PageKind.SIGNIN

    async def fill_first(self, selectors, value):
        self.filled[selectors[0]] = value
        return True

    async def fill_by_label(self, label, value, **kwargs):
        self.filled[label] = value
        return True

    async def human_click_by_name(self, pattern):
        return True

    async def dismiss_popups(self):
        pass

    async def human_click_css(self, selector):
        return True

    async def click_radio(self, label):
        return True

    async def click_css(self, selectors):
        # Continue after email, submit after password.
        if any("password" in str(k).lower()
               for k in self.filled):
            self.submitted = True
        return True

    async def click_by_names(self, patterns, **kwargs):
        self.submitted = True
        return True

    async def page_text(self):
        return "Sign in Password"

    async def save_storage_state(self):
        return {"cookies": [{"name": "session", "value": "x"}]}


def run_login_test(tmp_path, fake):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    db = Database(settings.db_path)
    box = SecretBox(settings.master_key)
    account_id = db.add_account("a@example.com", box.encrypt("secret"))
    result = asyncio.run(run_test_login(
        db, settings, box, account_id,
        session_factory=lambda: fake, poll_attempts=2, poll_delay=0))
    return db, account_id, result


def test_login_success_saves_session(tmp_path):
    fake = FakeSession()
    db, account_id, result = run_login_test(tmp_path, fake)
    assert result["ok"] is True and result["status"] == "success"
    assert fake.submitted
    account = db.list_accounts()[0]
    assert account["session_status"] == "valid"


def test_login_two_fa_reported(tmp_path):
    fake = FakeSession(after_submit=PageKind.TWO_FA)
    _, _, result = run_login_test(tmp_path, fake)
    assert result["ok"] is False
    assert result["status"] == "two_fa_required"


def test_login_wrong_password_reported(tmp_path):
    fake = FakeSession(after_submit=PageKind.SIGNIN)
    _, _, result = run_login_test(tmp_path, fake)
    assert result["ok"] is False and result["status"] == "failed"


class FakeWorkerSession:
    """Homepage -> Account -> Sign In -> Hi greeting."""

    def __init__(self, signed_in=False):
        self.signed_in = signed_in
        self.clicks = []
        self.page = type("P", (), {"url": "https://www.bestbuy.com/"})()

    async def page_text(self):
        return "Account Hi, Buyer" if self.signed_in else "Account Sign in"

    async def goto(self, url, **kwargs):
        self.page.url = url

    async def dismiss_popups(self):
        pass

    async def human_click_css(self, selector):
        self.clicks.append(selector)
        if "signInButton" in selector:
            self.page.url = "https://www.bestbuy.com/identity/signin"
        return True

    async def human_click_by_name(self, pattern):
        self.clicks.append(pattern)
        return True

    async def click_by_names(self, patterns, **kwargs):
        return True

    async def kind(self):
        from app.selectors import PageKind as PK
        return PK.SIGNIN


def _worker_with_fake(tmp_path, fake):
    from app.worker import CheckoutWorker
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    db = Database(settings.db_path)
    db.log_event = lambda *a, **k: None
    worker = CheckoutWorker(db, settings=settings)
    worker.session = fake
    return worker


def test_ensure_logged_in_skips_when_hi_greeting(tmp_path):
    fake = FakeWorkerSession(signed_in=True)
    worker = _worker_with_fake(tmp_path, fake)
    assert asyncio.run(
        worker._ensure_logged_in({"id": 1})) is True
    assert fake.clicks == []


def test_ensure_logged_in_homepage_account_signin(tmp_path):
    fake = FakeWorkerSession(signed_in=False)
    worker = _worker_with_fake(tmp_path, fake)

    async def fake_login_check(task):
        fake.signed_in = True
        return True

    worker.login_check = fake_login_check
    assert asyncio.run(
        worker._ensure_logged_in({"id": 1})) is True
    assert "#account-menu-account-button" in fake.clicks
    assert "[data-testid=signInButton]" in fake.clicks
