import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import generate_key
from app.main import create_app
from app.session_import import SessionImportError, parse_session


def test_parse_storage_state_json():
    text = json.dumps({"cookies": [
        {"name": "a", "value": "1", "domain": ".bestbuy.com",
         "path": "/", "expires": 9999999999, "httpOnly": True,
         "secure": True, "sameSite": "Lax"}],
        "origins": [{"origin": "https://www.bestbuy.com",
                     "localStorage": []}]})
    parsed = parse_session(text)
    assert parsed["bestbuy_cookies"] == 1 and parsed["expired"] == 0
    assert parsed["storage_state"]["origins"]


def test_parse_cookie_editor_array():
    text = json.dumps([
        {"name": "a", "value": "1", "domain": ".bestbuy.com",
         "expirationDate": 9999999999, "hostOnly": False,
         "session": False, "sameSite": "no_restriction"}])
    cookie = parse_session(text)["storage_state"]["cookies"][0]
    assert cookie["sameSite"] == "None"
    assert cookie["expires"] == 9999999999


def test_parse_netscape_and_header():
    netscape = (".bestbuy.com\tTRUE\t/\tTRUE\t9999999999\ta\t1\n"
                "#HttpOnly_.bestbuy.com\tTRUE\t/\tTRUE\t0\tb\t2\n")
    parsed = parse_session(netscape)
    assert parsed["cookies"] == 2
    assert parsed["storage_state"]["cookies"][1]["httpOnly"] is True

    header = parse_session("a=1; b=2")
    assert header["bestbuy_cookies"] == 2
    assert header["storage_state"]["cookies"][0]["domain"] == ".bestbuy.com"


def test_parse_rejects_non_bestbuy_and_garbage():
    with pytest.raises(SessionImportError):
        parse_session(json.dumps(
            [{"name": "a", "value": "1", "domain": ".example.com"}]))
    with pytest.raises(SessionImportError):
        parse_session("{not json")
    with pytest.raises(SessionImportError):
        parse_session("   ")


def test_import_session_endpoint(tmp_path):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    client = TestClient(create_app(settings))
    # Account without a password: session import is its login method.
    account_id = client.post(
        "/api/accounts", json={"email": "a@example.com"}).json()["id"]

    cookies = json.dumps(
        [{"name": "session", "value": "secret-cookie",
          "domain": ".bestbuy.com"}])
    response = client.post(f"/api/accounts/{account_id}/import-session",
                           json={"text": cookies})
    assert response.status_code == 200
    assert response.json()["bestbuy_cookies"] == 1
    assert "secret-cookie" not in response.text
    account = client.get("/api/accounts").json()[0]
    assert account["session_status"] == "imported"
    assert "secret-cookie" not in str(account)

    assert client.post("/api/accounts/9999/import-session",
                       json={"text": cookies}).status_code == 404
    bad = client.post(f"/api/accounts/{account_id}/import-session",
                      json={"text": "a=1"})
    # Header format defaults to bestbuy.com, so this one is accepted;
    # garbage JSON is not.
    assert bad.status_code == 200
    assert client.post(f"/api/accounts/{account_id}/import-session",
                       json={"text": "{oops"}).status_code == 400
