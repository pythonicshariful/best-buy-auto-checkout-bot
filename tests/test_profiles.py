import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main_module
from app.captcha_solver import CaptchaError, solve_captcha
from app.chrome_launch import _write_proxy_auth_extension
from app.config import Settings
from app.crypto import generate_key
from app.db import Database
from app.main import create_app


def make_client(tmp_path, with_key=True):
    settings = Settings(
        db_path=tmp_path / "bot.db",
        master_key=generate_key() if with_key else None,
    )
    return TestClient(create_app(settings))


def test_db_migration_adds_profile_columns(tmp_path):
    # Simulate a pre-feature database: old chrome_profiles shape only.
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE chrome_profiles (id INTEGER PRIMARY KEY,"
        " name TEXT NOT NULL UNIQUE, port INTEGER NOT NULL UNIQUE,"
        " account_id INTEGER, created_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO chrome_profiles VALUES (1, 'old', 9222, NULL,"
        " '2026-12-17T00:00:00+00:00')")
    conn.commit()
    conn.close()

    db = Database(path)
    columns = {r["name"] for r in
               db.conn.execute("PRAGMA table_info(chrome_profiles)")}
    assert {"proxy_id", "captcha_solver", "captcha_api_key_enc"} <= columns
    profile = db.get_chrome_profile(1)
    assert profile["name"] == "old"
    assert profile["captcha_solver"] == "none"
    assert profile["proxy_id"] is None
    assert profile["has_captcha_key"] is False
    assert "captcha_api_key_enc" not in profile
    assert db.get_max_open_profiles() == 3  # default
    db.close()


def test_max_open_profiles_setting_validation(tmp_path):
    client = make_client(tmp_path)
    assert client.get(
        "/api/settings/max-open-profiles").json() == {
            "max_open_profiles": 3}
    ok = client.put("/api/settings/max-open-profiles",
                    json={"max_open_profiles": 5})
    assert ok.status_code == 200
    assert ok.json() == {"max_open_profiles": 5}
    for bad in (0, 51, -1):
        response = client.put("/api/settings/max-open-profiles",
                              json={"max_open_profiles": bad})
        assert response.status_code == 400, bad
    assert client.get(
        "/api/settings/max-open-profiles").json() == {
            "max_open_profiles": 5}


def test_profile_create_with_proxy_and_solver_key_encrypted(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/proxies/import",
                json={"text": "1.2.3.4:8080:user:proxypass"})
    proxy_id = client.get("/api/proxies").json()[0]["id"]
    account_id = client.post("/api/accounts", json={
        "email": "a@example.com", "password": "secret"}).json()["id"]

    created = client.post("/api/chrome-profiles", json={
        "name": "acc-1", "account_id": account_id, "proxy_id": proxy_id,
        "captcha_solver": "capsolver", "captcha_api_key": "solver-key-123"})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["proxy_id"] == proxy_id
    assert body["captcha_solver"] == "capsolver"
    assert body["has_captcha_key"] is True
    assert "solver-key-123" not in created.text
    assert "captcha_api_key_enc" not in body

    listed = client.get("/api/chrome-profiles").json()
    assert listed[0]["has_captcha_key"] is True
    assert "solver-key-123" not in str(listed)

    # Bad solver / unknown proxy are refused.
    assert client.post("/api/chrome-profiles", json={
        "name": "x", "captcha_solver": "magic"}).status_code == 400
    assert client.post("/api/chrome-profiles", json={
        "name": "y", "proxy_id": 9999}).status_code == 400

    # Update rebinds proxy/solver; key stays stored and hidden.
    updated = client.put(f"/api/chrome-profiles/{body['id']}", json={
        "proxy_id": None, "captcha_solver": "nopecha"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["proxy_id"] is None
    assert updated.json()["captcha_solver"] == "nopecha"
    assert updated.json()["has_captcha_key"] is True
    assert "solver-key-123" not in updated.text


def test_launch_limit_refusal_and_already_open(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    client.put("/api/settings/max-open-profiles",
               json={"max_open_profiles": 1})
    first = client.post("/api/chrome-profiles",
                        json={"name": "one"}).json()
    second = client.post("/api/chrome-profiles",
                         json={"name": "two"}).json()

    launched = []
    monkeypatch.setattr(
        main_module, "launch_chrome",
        lambda folder, port, proxy=None: launched.append((port, proxy)) or {
            "pid": 1, "cdp_url": f"http://127.0.0.1:{port}",
            "profile_dir": str(folder)})
    # Only the first profile's Chrome is open.
    monkeypatch.setattr(main_module, "cdp_port_open",
                        lambda port: port == first["port"])

    refused = client.post(f"/api/chrome-profiles/{second['id']}/launch",
                          json={})
    assert refused.status_code == 409
    assert "max open profiles reached (1)" in refused.json()["detail"]
    assert launched == []

    # Re-launching the already-open profile is allowed.
    ok = client.post(f"/api/chrome-profiles/{first['id']}/launch", json={})
    assert ok.status_code == 200, ok.text
    assert launched == [(first["port"], None)]


def test_launch_passes_profile_proxy(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    client.post("/api/proxies/import",
                json={"text": "9.9.9.9:3128:alice:proxypass"})
    proxy_id = client.get("/api/proxies").json()[0]["id"]
    profile = client.post("/api/chrome-profiles", json={
        "name": "proxied", "proxy_id": proxy_id}).json()

    seen = {}

    def fake_launch(folder, port, proxy=None):
        seen.update(port=port, proxy=proxy)
        return {"pid": 1, "cdp_url": f"http://127.0.0.1:{port}",
                "profile_dir": str(folder)}

    monkeypatch.setattr(main_module, "launch_chrome", fake_launch)
    monkeypatch.setattr(main_module, "cdp_port_open", lambda port: False)
    response = client.post(
        f"/api/chrome-profiles/{profile['id']}/launch", json={})
    assert response.status_code == 200, response.text
    assert seen["proxy"] == {"host": "9.9.9.9", "port": 3128,
                             "username": "alice", "password": "proxypass"}
    # Password never leaks into the API response.
    assert "proxypass" not in response.text
    assert "9.9.9.9:3128" in response.json()["message"]


def test_proxy_auth_extension_files(tmp_path):
    ext = _write_proxy_auth_extension(tmp_path, "alice", "s3cret")
    manifest = json.loads((ext / "manifest.json").read_text())
    assert manifest["manifest_version"] == 3
    assert "webRequestAuthProvider" in manifest["permissions"]
    background = (ext / "background.js").read_text()
    assert "onAuthRequired" in background
    assert "alice" in background


def _run(coro):
    return asyncio.run(coro)


def test_captcha_2captcha_request_building():
    calls = []

    async def fake_http(method, url, params=None, json_body=None):
        calls.append((method, url, params, json_body))
        if url.endswith("in.php"):
            return json.dumps({"status": 1, "request": "job-1"})
        if len(calls) == 2:
            return json.dumps({"status": 0, "request": "CAPCHA_NOT_READY"})
        return json.dumps({"status": 1, "request": "token-abc"})

    token = _run(solve_captcha(
        "2captcha", "KEY", "recaptcha", "site-key",
        "https://www.bestbuy.com/product/x", poll_interval=0,
        http=fake_http))
    assert token == "token-abc"
    assert calls[0][2]["method"] == "userrecaptcha"
    assert calls[0][2]["googlekey"] == "site-key"
    assert calls[0][2]["pageurl"].endswith("/product/x")
    assert calls[1][2]["action"] == "get" and calls[1][2]["id"] == "job-1"


def test_captcha_capsolver_and_nopecha_request_building():
    async def capsolver_http(method, url, params=None, json_body=None):
        if url.endswith("createTask"):
            assert json_body["task"]["type"] == "AntiTurnstileTaskProxyless"
            assert json_body["task"]["websiteKey"] == "sk"
            return json.dumps({"errorId": 0, "taskId": "t-1"})
        return json.dumps({"errorId": 0, "status": "ready",
                           "solution": {"token": "ts-token"}})

    assert _run(solve_captcha(
        "capsolver", "KEY", "turnstile", "sk", "https://example.com",
        poll_interval=0, http=capsolver_http)) == "ts-token"

    async def nopecha_http(method, url, params=None, json_body=None):
        if method == "POST":
            assert json_body["type"] == "hcaptcha"
            assert json_body["sitekey"] == "sk"
            return json.dumps({"data": "job-9"})
        assert params["id"] == "job-9"
        return json.dumps({"data": "hc-token"})

    assert _run(solve_captcha(
        "nopecha", "KEY", "hcaptcha", "sk", "https://example.com",
        poll_interval=0, http=nopecha_http)) == "hc-token"


def test_captcha_errors_are_clear_and_keyless():
    with pytest.raises(CaptchaError, match="no captcha solver"):
        _run(solve_captcha("none", None, "recaptcha", "sk", "https://x"))
    with pytest.raises(CaptchaError, match="no API key"):
        _run(solve_captcha("2captcha", None, "recaptcha", "sk", "https://x"))
    with pytest.raises(CaptchaError, match="unknown captcha solver"):
        _run(solve_captcha("magic", "KEY", "recaptcha", "sk", "https://x"))

    async def rejecting_http(method, url, params=None, json_body=None):
        return json.dumps({"status": 0, "request": "ERROR_ZERO_BALANCE"})

    with pytest.raises(CaptchaError, match="ERROR_ZERO_BALANCE") as exc:
        _run(solve_captcha("2captcha", "SECRETKEY", "recaptcha", "sk",
                           "https://x", poll_interval=0, http=rejecting_http))
    assert "SECRETKEY" not in str(exc.value)
