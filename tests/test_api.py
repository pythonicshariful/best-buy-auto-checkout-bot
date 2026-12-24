import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from app.config import Settings
from app.crypto import generate_key
from app.main import create_app


def make_client(tmp_path, with_key=True):
    settings = Settings(
        db_path=tmp_path / "bot.db",
        master_key=generate_key() if with_key else None,
    )
    return TestClient(create_app(settings))


def test_health_and_dashboard(tmp_path):
    client = make_client(tmp_path)
    health = client.get("/health").json()
    assert health["status"] == "ok" and health["dry_run_default"] is True
    assert client.get("/").status_code == 200


def test_account_proxy_product_task_flow(tmp_path):
    client = make_client(tmp_path)
    account = client.post("/api/accounts",
                          json={"email": "a@example.com", "password": "secret"})
    assert account.status_code == 200
    accounts = client.get("/api/accounts").json()
    assert accounts[0]["email"] == "a@example.com"
    assert "secret" not in str(accounts)

    imported = client.post("/api/proxies/import", json={
        "text": "1.2.3.4:8080:user:pass\nbad-line\n5.6.7.8:3128"}).json()
    assert imported["imported"] == 2 and len(imported["errors"]) == 1

    product_id = client.post("/api/products", json={
        "url": "https://example.com/item", "sku": "123",
        "max_price": 100}).json()["id"]
    task = client.post("/api/tasks", json={
        "product_id": product_id,
        "account_id": accounts[0]["id"]}).json()
    assert task["state"] == "CREATED" and task["dry_run"] is True
    assert client.get("/api/stats").json()["tasks"] == 1
    cancelled = client.post(f"/api/tasks/{task['id']}/cancel").json()
    assert cancelled["state"] == "CANCELLED"


def test_dashboard_has_add_forms_and_product_list(tmp_path):
    client = make_client(tmp_path)
    html = client.get("/").text
    for form_id in ("account-form", "product-form", "account-import-form",
                    "proxy-import-form", "task-form", "batch-form"):
        assert f'id="{form_id}"' in html
    assert client.get("/api/products").json() == []
    client.post("/api/products", json={
        "url": "https://www.bestbuy.com/site/example/123.p",
        "title": "Example", "sku": "123", "max_price": 999.99, "quantity": 2})
    products = client.get("/api/products").json()
    assert len(products) == 1
    assert products[0]["title"] == "Example"
    assert products[0]["max_price"] == 999.99
    assert products[0]["quantity"] == 2


def test_refuses_plaintext_secret_without_master_key(tmp_path):
    client = make_client(tmp_path, with_key=False)
    response = client.post("/api/accounts",
                           json={"email": "a@example.com", "password": "secret"})
    assert response.status_code == 400


def seed_account_product_task(client):
    account_id = client.post("/api/accounts", json={
        "email": "a@example.com", "password": "secret"}).json()["id"]
    product_id = client.post("/api/products", json={
        "url": "https://example.com/item", "title": "Item"}).json()["id"]
    task_id = client.post("/api/tasks", json={
        "product_id": product_id, "account_id": account_id}).json()["id"]
    return account_id, product_id, task_id


def test_delete_account_product_task_and_proxy(tmp_path):
    client = make_client(tmp_path)
    account_id, product_id, task_id = seed_account_product_task(client)
    client.post("/api/proxies/import", json={"text": "1.2.3.4:8080"})
    proxy_id = client.get("/api/proxies").json()[0]["id"]

    deleted = client.delete(f"/api/tasks/{task_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.get("/api/tasks").json() == []
    # The task's events went with it; no orphans left behind.
    assert client.get("/api/events", params={"task_id": task_id}).json() == []

    assert client.delete(f"/api/accounts/{account_id}").status_code == 200
    assert client.delete(f"/api/products/{product_id}").status_code == 200
    assert client.delete(f"/api/proxies/{proxy_id}").status_code == 200
    stats = client.get("/api/stats").json()
    assert stats["accounts"] == stats["products"] == 0
    assert stats["tasks"] == stats["proxies"] == 0


def test_delete_unknown_id_is_404(tmp_path):
    client = make_client(tmp_path)
    for kind in ("accounts", "products", "tasks", "proxies"):
        response = client.delete(f"/api/{kind}/9999")
        assert response.status_code == 404, kind
        assert "not found" in response.json()["detail"]


def test_delete_referenced_account_and_product_is_409(tmp_path):
    client = make_client(tmp_path)
    account_id, product_id, task_id = seed_account_product_task(client)

    # Product delete still refuses while a task uses it.
    response = client.delete(f"/api/products/{product_id}")
    assert response.status_code == 409
    assert "task" in response.json()["detail"]
    assert len(client.get("/api/products").json()) == 1

    # Account delete cascades its tasks (2026-12-21: delete
    # appeared broken when tasks existed).
    assert client.delete(f"/api/accounts/{account_id}").status_code == 200
    assert len(client.get("/api/accounts").json()) == 0
    assert client.delete(f"/api/tasks/{task_id}").status_code == 404
    assert client.delete(f"/api/products/{product_id}").status_code == 200


def test_delete_task_with_order_is_409_and_proxy_unassigns(tmp_path):
    settings = Settings(db_path=tmp_path / "bot.db",
                        master_key=generate_key())
    app = create_app(settings)
    client = TestClient(app)
    account_id, product_id, task_id = seed_account_product_task(client)
    client.post("/api/proxies/import", json={"text": "1.2.3.4:8080"})
    proxy_id = client.get("/api/proxies").json()[0]["id"]
    db = app.state.db
    db.conn.execute("UPDATE tasks SET proxy_id=? WHERE id=?",
                    (proxy_id, task_id))
    db.conn.commit()

    # Deleting the proxy unassigns it from the task instead of failing.
    response = client.delete(f"/api/proxies/{proxy_id}")
    assert response.status_code == 200
    assert "1 task(s) unassigned" in response.json()["message"]
    assert client.get("/api/tasks").json()[0]["proxy_id"] is None

    # A task with an order keeps its history: delete is refused.
    db.conn.execute(
        "INSERT INTO orders(task_id, order_number, placed_at)"
        " VALUES (?, '123-456', '2026-12-17T00:00:00+00:00')", (task_id,))
    db.conn.commit()
    response = client.delete(f"/api/tasks/{task_id}")
    assert response.status_code == 409
    assert "order" in response.json()["detail"]
    assert len(client.get("/api/tasks").json()) == 1


def test_run_task_dry_run_against_fixture(tmp_path):
    import time
    from pathlib import Path as _Path

    settings = Settings(db_path=tmp_path / "bot.db",
                        log_dir=tmp_path / "logs",
                        master_key=generate_key())
    site = _Path(__file__).parent / "fixtures" / "site"
    with TestClient(create_app(settings)) as client:
        account_id = client.post("/api/accounts", json={
            "email": "a@example.com", "password": "secret"}).json()["id"]
        product_id = client.post("/api/products", json={
            "url": (site / "product.html").as_uri(), "sku": "1234567",
            "title": "Fixture", "max_price": 100}).json()["id"]
        task_id = client.post("/api/tasks", json={
            "product_id": product_id, "account_id": account_id,
            "dry_run": True}).json()["id"]

        started = client.post(f"/api/tasks/{task_id}/run")
        assert started.status_code == 200
        assert started.json()["started"] is True

        deadline = time.time() + 60
        state = None
        while time.time() < deadline:
            tasks = client.get("/api/tasks").json()
            state = tasks[0]["state"]
            if state in ("CANCELLED", "FAILED", "NEEDS_MANUAL", "SUCCESS"):
                break
            time.sleep(0.5)
        # Dry-run walks to cart verify and stops before payment.
        assert state == "CANCELLED", state
        events = client.get("/api/events",
                            params={"task_id": task_id}).json()
        assert any("dry-run complete" in e["message"] for e in events)
        # A finished task cannot be run again.
        assert client.post(f"/api/tasks/{task_id}/run").status_code == 409
        assert client.post("/api/tasks/9999/run").status_code == 404


def test_batch_api_plans_group_tasks_without_starting(tmp_path):
    client = make_client(tmp_path)
    for email, group in (("a@example.com", "wave1"),
                         ("b@example.com", "wave1"),
                         ("c@example.com", "wave2")):
        client.post("/api/accounts", json={
            "email": email, "password": "secret", "group_name": group})
    product_id = client.post("/api/products", json={
        "url": "https://example.com/item", "title": "Item"}).json()["id"]

    res = client.post("/api/batches", json={
        "product_id": product_id, "group_name": "wave1",
        "dry_run": True, "start": False})
    assert res.status_code == 200
    body = res.json()
    assert body["tasks"] == 2 and body["dry_run"] is True
    assert body["started"] is False
    summary = client.get(f"/api/batches/{body['batch_id']}").json()
    assert summary["tasks_by_state"] == {"CREATED": 2}
    # Skipped-duplicate is a list of account ids (accounts that already
    # ordered this product); a fresh plan skips nobody.
    assert body["skipped_duplicate_accounts"] == []
    # Unknown group matches no active accounts.
    empty = client.post("/api/batches", json={
        "product_id": product_id, "group_name": "nope", "start": False})
    assert empty.status_code == 400
