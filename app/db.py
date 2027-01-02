"""SQLite storage (WAL mode). One local file, no database server.

Secrets are stored only as encrypted blobs (see app.crypto). Plaintext
passwords must never be written here or returned by the API.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .state_machine import TaskState, transition

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_enc TEXT,
    storage_state_enc TEXT,
    session_status TEXT NOT NULL DEFAULT 'unknown',
    group_name TEXT NOT NULL DEFAULT 'default',
    -- Which store this account belongs to: bestbuy | pcrichard.
    site TEXT NOT NULL DEFAULT 'bestbuy',
    status TEXT NOT NULL DEFAULT 'active',
    last_login_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_accounts (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL DEFAULT 993,
    username TEXT NOT NULL,
    app_password_enc TEXT
);
CREATE TABLE IF NOT EXISTS proxies (
    id INTEGER PRIMARY KEY,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    username TEXT,
    password_enc TEXT,
    exit_ip TEXT,
    latency_ms INTEGER,
    health TEXT NOT NULL DEFAULT 'unknown',
    cooldown_until TEXT,
    last_used_at TEXT,
    UNIQUE(host, port, username)
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    -- bestbuy | pcrichard; old rows default to bestbuy.
    site TEXT NOT NULL DEFAULT 'bestbuy',
    url TEXT NOT NULL,
    sku TEXT,
    title TEXT,
    max_price REAL,
    quantity INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS addresses (
    id INTEGER PRIMARY KEY,
    account_id INTEGER REFERENCES accounts(id),
    name TEXT, line1 TEXT, line2 TEXT, city TEXT, state TEXT, zip TEXT, phone TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    -- bestbuy | pcrichard; old rows default to bestbuy.
    site TEXT NOT NULL DEFAULT 'bestbuy',
    product_id INTEGER NOT NULL REFERENCES products(id),
    -- NULL for guest-checkout tasks (no Best Buy account).
    account_id INTEGER REFERENCES accounts(id),
    proxy_id INTEGER REFERENCES proxies(id),
    state TEXT NOT NULL DEFAULT 'CREATED',
    priority INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id),
    ts TEXT NOT NULL,
    state TEXT,
    message TEXT NOT NULL,
    screenshot_path TEXT
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    order_number TEXT,
    total REAL,
    status TEXT NOT NULL DEFAULT 'placed',
    placed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chrome_profiles (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    port INTEGER NOT NULL UNIQUE,
    account_id INTEGER REFERENCES accounts(id),
    proxy_id INTEGER REFERENCES proxies(id),
    captcha_solver TEXT NOT NULL DEFAULT 'none',
    captcha_api_key_enc TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id),
    dry_run INTEGER NOT NULL DEFAULT 1,
    concurrency INTEGER NOT NULL DEFAULT 20,
    status TEXT NOT NULL DEFAULT 'created',
    created_at TEXT NOT NULL,
    finished_at TEXT
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReferencedError(Exception):
    """Delete refused: other rows still reference this one.

    Raised instead of cascading so task/order history (which the
    duplicate-order guard relies on) is never silently destroyed.
    """


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        # Migration for databases created before batches existed.
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        if "batch_id" not in columns:
            self.conn.execute(
                "ALTER TABLE tasks ADD COLUMN batch_id INTEGER REFERENCES batches(id)")
        # Migration: per-profile proxy + captcha solver columns.
        profile_columns = {r["name"] for r in
                           self.conn.execute("PRAGMA table_info(chrome_profiles)")}
        for column, ddl in (
                ("proxy_id",
                 "ALTER TABLE chrome_profiles ADD COLUMN proxy_id"
                 " INTEGER REFERENCES proxies(id)"),
                ("captcha_solver",
                 "ALTER TABLE chrome_profiles ADD COLUMN captcha_solver"
                 " TEXT NOT NULL DEFAULT 'none'"),
                ("captcha_api_key_enc",
                 "ALTER TABLE chrome_profiles ADD COLUMN"
                 " captcha_api_key_enc TEXT")):
            if column not in profile_columns:
                self.conn.execute(ddl)
        task_columns = {r["name"] for r in
                        self.conn.execute("PRAGMA table_info(tasks)")}
        if "payment_method" not in task_columns:
            self.conn.execute(
                "ALTER TABLE tasks ADD COLUMN payment_method"
                " TEXT NOT NULL DEFAULT 'card'")
        # Guest checkout + fulfillment columns (2026-12-24).
        # guest_details_enc holds the whole guest payload (contact,
        # address, card) as ONE encrypted blob; card number/CVV are
        # never stored or logged in plaintext.
        task_columns = {r["name"] for r in
                        self.conn.execute("PRAGMA table_info(tasks)")}
        for column, ddl in (
                ("checkout_mode",
                 "ALTER TABLE tasks ADD COLUMN checkout_mode"
                 " TEXT NOT NULL DEFAULT 'account'"),
                ("fulfillment",
                 "ALTER TABLE tasks ADD COLUMN fulfillment TEXT"),
                ("pickup_zip",
                 "ALTER TABLE tasks ADD COLUMN pickup_zip TEXT"),
                ("pickup_store",
                 "ALTER TABLE tasks ADD COLUMN pickup_store TEXT"),
                ("guest_details_enc",
                 "ALTER TABLE tasks ADD COLUMN guest_details_enc TEXT"),
                ("shipping_speed",
                 "ALTER TABLE tasks ADD COLUMN shipping_speed"
                 " TEXT NOT NULL DEFAULT 'standard'")):
            if column not in task_columns:
                self.conn.execute(ddl)
        # Older DBs made account_id NOT NULL; guest tasks need NULL.
        # Rebuild the table once, preserving every existing row.
        info = {r["name"]: r for r in
                self.conn.execute("PRAGMA table_info(tasks)")}
        if info.get("account_id") is not None and info["account_id"]["notnull"]:
            cols = [r["name"] for r in
                    self.conn.execute("PRAGMA table_info(tasks)")]
            col_list = ", ".join(cols)
            self.conn.execute("PRAGMA foreign_keys=OFF")
            self.conn.execute("ALTER TABLE tasks RENAME TO tasks_old")
            self.conn.executescript(SCHEMA)
            # executescript recreated tasks without migration columns;
            # re-add any that the old table had.
            new_cols = {r["name"] for r in
                        self.conn.execute("PRAGMA table_info(tasks)")}
            for column in cols:
                if column not in new_cols:
                    self.conn.execute(
                        f"ALTER TABLE tasks ADD COLUMN {column}")
            self.conn.execute(
                f"INSERT INTO tasks ({col_list})"
                f" SELECT {col_list} FROM tasks_old")
            self.conn.execute("DROP TABLE tasks_old")
            self.conn.execute("PRAGMA foreign_keys=ON")
        # Site selector (2027-01-02): bestbuy | pcrichard on tasks,
        # products and accounts. Existing rows are all Best Buy, so
        # the column default backfills them correctly. Each ALTER
        # is guarded by PRAGMA table_info so a DB where the tables
        # already exist without the column migrates in place.
        for table in ("tasks", "products", "accounts"):
            cols = {r["name"] for r in
                    self.conn.execute(f"PRAGMA table_info({table})")}
            if "site" not in cols:
                self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN site"
                    " TEXT NOT NULL DEFAULT 'bestbuy'")
        acct_columns = {r["name"] for r in
                        self.conn.execute("PRAGMA table_info(accounts)")}
        for column, ddl in (
                ("paypal_email",
                 "ALTER TABLE accounts ADD COLUMN paypal_email TEXT"),
                ("paypal_password_enc",
                 "ALTER TABLE accounts ADD COLUMN"
                 " paypal_password_enc TEXT"),
                ("card_cvv_enc",
                 "ALTER TABLE accounts ADD COLUMN"
                 " card_cvv_enc TEXT")):
            if column not in acct_columns:
                self.conn.execute(ddl)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- accounts ------------------------------------------------------
    def add_account(self, email: str, password_enc: str | None,
                    group_name: str = "default",
                    site: str = "bestbuy") -> int:
        cur = self.conn.execute(
            "INSERT INTO accounts(email, password_enc, group_name, site,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (email, password_enc, group_name, site or "bestbuy", _now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_accounts(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT a.id, a.email, a.session_status, a.group_name, a.site,"
            " a.status, a.last_login_at,"
            " (a.password_enc IS NOT NULL) AS has_password,"
            " EXISTS(SELECT 1 FROM email_accounts e"
            "        WHERE e.account_id=a.id"
            "        AND e.app_password_enc IS NOT NULL) AS has_imap,"
            " (a.paypal_password_enc IS NOT NULL) AS has_paypal,"
            " (a.card_cvv_enc IS NOT NULL) AS has_cvv"
            " FROM accounts a ORDER BY a.id"
        ).fetchall()
        return [dict(r) for r in rows]

    def update_account(self, account_id: int, email=None,
                       password_enc=None, group_name=None,
                       imap_host=None, imap_username=None,
                       imap_app_password_enc=None, paypal_email=None,
                       paypal_password_enc=None, card_cvv_enc=None) -> bool:
        row = self.conn.execute(
            "SELECT id FROM accounts WHERE id=?",
            (account_id,)).fetchone()
        if row is None:
            return False
        sets, vals = [], []
        if email:
            sets.append("email=?"); vals.append(email)
        if password_enc:
            sets.append("password_enc=?"); vals.append(password_enc)
        if group_name:
            sets.append("group_name=?"); vals.append(group_name)
        if paypal_email:
            sets.append("paypal_email=?"); vals.append(paypal_email)
        if paypal_password_enc:
            sets.append("paypal_password_enc=?")
            vals.append(paypal_password_enc)
        if card_cvv_enc:
            sets.append("card_cvv_enc=?")
            vals.append(card_cvv_enc)
        if sets:
            self.conn.execute(
                f"UPDATE accounts SET {', '.join(sets)} WHERE id=?",
                (*vals, account_id))
        if imap_host or imap_username or imap_app_password_enc:
            existing = self.conn.execute(
                "SELECT id, imap_host, username, app_password_enc"
                " FROM email_accounts WHERE account_id=?",
                (account_id,)).fetchone()
            host = imap_host or (existing["imap_host"]
                                 if existing else "imap.gmail.com")
            user = imap_username or (existing["username"]
                                     if existing else email)
            secret = imap_app_password_enc or (
                existing["app_password_enc"] if existing else None)
            if existing:
                self.conn.execute(
                    "UPDATE email_accounts SET imap_host=?,"
                    " username=?, app_password_enc=? WHERE id=?",
                    (host, user, secret, existing["id"]))
            else:
                self.conn.execute(
                    "INSERT INTO email_accounts(account_id,"
                    " imap_host, username, app_password_enc)"
                    " VALUES (?, ?, ?, ?)",
                    (account_id, host, user, secret))
        self.conn.commit()
        return True

    # -- settings ------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value))
        self.conn.commit()

    def get_max_open_profiles(self) -> int:
        raw = self.get_setting("max_open_profiles", "3")
        try:
            return max(1, min(50, int(raw)))
        except (TypeError, ValueError):
            return 3

    def set_max_open_profiles(self, value: int) -> int:
        if not 1 <= int(value) <= 50:
            raise ValueError("max_open_profiles must be between 1 and 50")
        self.set_setting("max_open_profiles", str(int(value)))
        return int(value)

    # -- chrome profiles ----------------------------------------------
    @staticmethod
    def _public_profile(row: dict) -> dict:
        """Profile row safe for the API: never carries the solver key."""
        public = {k: v for k, v in row.items()
                  if k != "captcha_api_key_enc"}
        public["has_captcha_key"] = bool(row.get("captcha_api_key_enc"))
        return public

    def add_chrome_profile(self, name: str,
                           account_id: int | None = None,
                           proxy_id: int | None = None,
                           captcha_solver: str = "none",
                           captcha_api_key_enc: str | None = None) -> dict:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(port), 9221) AS p FROM chrome_profiles"
        ).fetchone()
        port = int(row["p"]) + 1
        cur = self.conn.execute(
            "INSERT INTO chrome_profiles(name, port, account_id, proxy_id,"
            " captcha_solver, captcha_api_key_enc, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, port, account_id, proxy_id, captcha_solver,
             captcha_api_key_enc, _now()))
        self.conn.commit()
        return self._public_profile(
            self.get_chrome_profile(int(cur.lastrowid), internal=True))

    def update_chrome_profile(self, profile_id: int, **fields) -> dict | None:
        allowed = {"name", "account_id", "proxy_id", "captcha_solver",
                   "captcha_api_key_enc"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if self.get_chrome_profile(profile_id, internal=True) is None:
            return None
        if updates:
            assignments = ", ".join(f"{k}=?" for k in updates)
            self.conn.execute(
                f"UPDATE chrome_profiles SET {assignments} WHERE id=?",
                (*updates.values(), profile_id))
            self.conn.commit()
        return self._public_profile(
            self.get_chrome_profile(profile_id, internal=True))

    def list_chrome_profiles(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM chrome_profiles ORDER BY id").fetchall()
        return [self._public_profile(dict(r)) for r in rows]

    def get_chrome_profile(self, profile_id: int,
                           internal: bool = False) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM chrome_profiles WHERE id=?",
            (profile_id,)).fetchone()
        if row is None:
            return None
        return dict(row) if internal else self._public_profile(dict(row))

    def chrome_profile_for_account(self, account_id: int) -> dict | None:
        """Internal row (may carry encrypted key) for worker use."""
        row = self.conn.execute(
            "SELECT * FROM chrome_profiles WHERE account_id=?"
            " ORDER BY id LIMIT 1", (account_id,)).fetchone()
        return dict(row) if row else None

    def delete_chrome_profile(self, profile_id: int) -> dict | None:
        cur = self.conn.execute(
            "DELETE FROM chrome_profiles WHERE id=?", (profile_id,))
        self.conn.commit()
        return {"deleted": profile_id} if cur.rowcount else None

    def save_storage_state(self, account_id: int, storage_state_enc: str,
                           status: str = "valid") -> None:
        self.conn.execute(
            "UPDATE accounts SET storage_state_enc=?, session_status=?,"
            " last_login_at=? WHERE id=?",
            (storage_state_enc, status, _now(), account_id),
        )
        self.conn.commit()

    # -- proxies -------------------------------------------------------
    def add_proxy(self, host: str, port: int, username: str | None,
                  password_enc: str | None) -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO proxies(host, port, username, password_enc)"
            " VALUES (?, ?, ?, ?)",
            (host, port, username, password_enc),
        )
        self.conn.commit()
        if cur.lastrowid:
            return int(cur.lastrowid)
        row = self.conn.execute(
            "SELECT id FROM proxies WHERE host=? AND port=? AND username IS ?",
            (host, port, username),
        ).fetchone()
        return int(row["id"])

    def get_proxy(self, proxy_id: int) -> dict | None:
        """Internal row including encrypted password (never via API)."""
        row = self.conn.execute(
            "SELECT * FROM proxies WHERE id=?", (proxy_id,)).fetchone()
        return dict(row) if row else None

    def list_proxies(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, host, port, username, exit_ip, latency_ms, health,"
            " cooldown_until, last_used_at FROM proxies ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    # -- products & tasks ---------------------------------------------
    def add_product(self, url: str, sku: str | None, title: str | None,
                    max_price: float | None, quantity: int = 1,
                    site: str = "bestbuy") -> int:
        cur = self.conn.execute(
            "INSERT INTO products(site, url, sku, title, max_price,"
            " quantity) VALUES (?, ?, ?, ?, ?, ?)",
            (site or "bestbuy", url, sku, title, max_price, quantity),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_products(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, site, url, sku, title, max_price, quantity"
            " FROM products ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def create_task(self, product_id: int, account_id: int | None,
                    dry_run: bool = True, priority: int = 0,
                    payment_method: str = "card",
                    checkout_mode: str = "account",
                    fulfillment: str | None = None,
                    pickup_zip: str | None = None,
                    pickup_store: str | None = None,
                    guest_details_enc: str | None = None,
                    shipping_speed: str = "standard",
                    site: str = "bestbuy") -> int:
        cur = self.conn.execute(
            "INSERT INTO tasks(product_id, account_id, dry_run, priority,"
            " payment_method, checkout_mode, fulfillment, pickup_zip,"
            " pickup_store, guest_details_enc, shipping_speed, site,"
            " created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (product_id, account_id, int(dry_run), priority,
             payment_method, checkout_mode, fulfillment, pickup_zip,
             pickup_store, guest_details_enc, shipping_speed,
             site or "bestbuy", _now()),
        )
        self.conn.commit()
        task_id = int(cur.lastrowid)
        self.log_event(task_id, TaskState.CREATED, "task created")
        return task_id

    def get_task(self, task_id: int, internal: bool = False) -> dict | None:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            return None
        task = dict(row)
        if not internal:
            # Encrypted guest payload (contains card) never leaves
            # the worker through the API.
            task.pop("guest_details_enc", None)
        return task

    def list_tasks(self, limit: int = 200) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM tasks ORDER BY priority DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()
        tasks = []
        for r in rows:
            task = dict(r)
            task.pop("guest_details_enc", None)
            tasks.append(task)
        return tasks

    def set_task_state(self, task_id: int, target: TaskState,
                       message: str = "") -> TaskState:
        task = self.get_task(task_id)
        if task is None:
            raise KeyError(f"task {task_id} not found")
        new_state = transition(TaskState(task["state"]), target)
        finished = _now() if new_state.value in ("SUCCESS", "FAILED", "CANCELLED") else None
        self.conn.execute(
            "UPDATE tasks SET state=?, finished_at=COALESCE(?, finished_at) WHERE id=?",
            (new_state.value, finished, task_id),
        )
        self.conn.commit()
        self.log_event(task_id, new_state, message or new_state.value)
        return new_state

    def has_successful_order(self, account_id: int, product_id: int) -> bool:
        """Duplicate-order guard: one successful order per account+product."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM orders o JOIN tasks t ON t.id=o.task_id"
            " WHERE t.account_id=? AND t.product_id=? AND o.status='placed'",
            (account_id, product_id),
        ).fetchone()
        return row["n"] > 0

    # -- deletes ---------------------------------------------------------
    # Each returns a result dict, or None if the id does not exist.
    # ReferencedError = refused because dependent rows exist (the API
    # maps that to 409); nothing is deleted in that case.
    def _ref_count(self, table: str, column: str, row_id: int) -> int:
        row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE {column}=?",
            (row_id,)).fetchone()
        return int(row["n"])

    def _exists(self, table: str, row_id: int) -> bool:
        return self._ref_count(table, "id", row_id) > 0

    def delete_account(self, account_id: int) -> dict | None:
        if not self._exists("accounts", account_id):
            return None
        orders = self.conn.execute(
            "SELECT COUNT(*) c FROM orders o JOIN tasks t"
            " ON o.task_id=t.id WHERE t.account_id=?",
            (account_id,)).fetchone()["c"]
        if orders:
            raise ReferencedError(
                f"account {account_id} has {orders} order(s); "
                "order history is kept, account not deleted")
        with self.conn:
            # Cascade: its tasks/events go with the account
            # (delete appeared broken when tasks existed,
            # live 2026-12-21).
            self.conn.execute(
                "DELETE FROM events WHERE task_id IN"
                " (SELECT id FROM tasks WHERE account_id=?)",
                (account_id,))
            self.conn.execute(
                "DELETE FROM tasks WHERE account_id=?",
                (account_id,))
            self.conn.execute(
                "UPDATE chrome_profiles SET account_id=NULL"
                " WHERE account_id=?", (account_id,))
            # Owned config rows go with the account.
            self.conn.execute(
                "DELETE FROM email_accounts WHERE account_id=?", (account_id,))
            self.conn.execute(
                "DELETE FROM addresses WHERE account_id=?", (account_id,))
            self.conn.execute("DELETE FROM accounts WHERE id=?", (account_id,))
        return {"id": account_id, "deleted": True,
                "message": f"account {account_id} deleted"}

    def delete_product(self, product_id: int) -> dict | None:
        if not self._exists("products", product_id):
            return None
        tasks = self._ref_count("tasks", "product_id", product_id)
        if tasks:
            raise ReferencedError(
                f"product {product_id} is used by {tasks} task(s); "
                "delete those tasks first")
        with self.conn:
            # Batch rows for this product have no tasks left once the
            # check above passes, so they go with the product.
            batches = self.conn.execute(
                "DELETE FROM batches WHERE product_id=?",
                (product_id,)).rowcount
            self.conn.execute("DELETE FROM products WHERE id=?", (product_id,))
        return {"id": product_id, "deleted": True,
                "message": f"product {product_id} deleted "
                           f"(with {batches} empty batch(es))"}

    def delete_task(self, task_id: int) -> dict | None:
        if not self._exists("tasks", task_id):
            return None
        orders = self._ref_count("orders", "task_id", task_id)
        if orders:
            raise ReferencedError(
                f"task {task_id} has {orders} order(s); order history "
                "is kept, so this task cannot be deleted")
        with self.conn:
            events = self.conn.execute(
                "DELETE FROM events WHERE task_id=?", (task_id,)).rowcount
            self.conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        return {"id": task_id, "deleted": True,
                "message": f"task {task_id} deleted "
                           f"(with {events} event(s))"}

    def delete_proxy(self, proxy_id: int) -> dict | None:
        if not self._exists("proxies", proxy_id):
            return None
        with self.conn:
            # Tasks keep running without a proxy rather than blocking.
            unassigned = self.conn.execute(
                "UPDATE tasks SET proxy_id=NULL WHERE proxy_id=?",
                (proxy_id,)).rowcount
            self.conn.execute(
                "UPDATE chrome_profiles SET proxy_id=NULL WHERE proxy_id=?",
                (proxy_id,))
            self.conn.execute("DELETE FROM proxies WHERE id=?", (proxy_id,))
        return {"id": proxy_id, "deleted": True,
                "message": f"proxy {proxy_id} deleted "
                           f"({unassigned} task(s) unassigned)"}

    # -- batches ---------------------------------------------------------
    def upsert_account(self, email: str, password_enc: str | None,
                       group_name: str = "default") -> tuple[int, bool]:
        row = self.conn.execute(
            "SELECT id FROM accounts WHERE email=?", (email,)).fetchone()
        if row:
            if password_enc:
                self.conn.execute(
                    "UPDATE accounts SET password_enc=?, group_name=? WHERE id=?",
                    (password_enc, group_name, row["id"]))
                self.conn.commit()
            return int(row["id"]), False
        return self.add_account(email, password_enc, group_name), True

    def account_ids(self, group_name: str | None = None,
                    ids: list[int] | None = None) -> list[int]:
        if ids:
            marks = ",".join("?" * len(ids))
            rows = self.conn.execute(
                f"SELECT id FROM accounts WHERE id IN ({marks}) AND status='active'"
                " ORDER BY id", ids).fetchall()
        elif group_name:
            rows = self.conn.execute(
                "SELECT id FROM accounts WHERE group_name=? AND status='active'"
                " ORDER BY id", (group_name,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id FROM accounts WHERE status='active' ORDER BY id").fetchall()
        return [int(r["id"]) for r in rows]

    def create_batch(self, product_id: int, dry_run: bool,
                     concurrency: int) -> int:
        cur = self.conn.execute(
            "INSERT INTO batches(product_id, dry_run, concurrency, created_at)"
            " VALUES (?, ?, ?, ?)",
            (product_id, int(dry_run), concurrency, _now()))
        self.conn.commit()
        return int(cur.lastrowid)

    def set_batch_status(self, batch_id: int, status: str) -> None:
        finished = _now() if status in ("finished", "cancelled") else None
        self.conn.execute(
            "UPDATE batches SET status=?, finished_at=COALESCE(?, finished_at)"
            " WHERE id=?", (status, finished, batch_id))
        self.conn.commit()

    def add_task_to_batch(self, batch_id: int, task_id: int) -> None:
        self.conn.execute("UPDATE tasks SET batch_id=? WHERE id=?",
                          (batch_id, task_id))
        self.conn.commit()

    def batch_summary(self, batch_id: int) -> dict | None:
        batch = self.conn.execute(
            "SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if not batch:
            return None
        by_state = {
            r["state"]: r["n"] for r in self.conn.execute(
                "SELECT state, COUNT(*) AS n FROM tasks WHERE batch_id=?"
                " GROUP BY state", (batch_id,)).fetchall()
        }
        return {**dict(batch), "tasks_by_state": by_state,
                "total_tasks": sum(by_state.values())}

    # -- events & stats -------------------------------------------------
    def log_event(self, task_id: int | None, state: TaskState | None,
                  message: str, screenshot_path: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO events(task_id, ts, state, message, screenshot_path)"
            " VALUES (?, ?, ?, ?, ?)",
            (task_id, _now(), state.value if state else None, message, screenshot_path),
        )
        self.conn.commit()

    def list_events(self, task_id: int | None = None, limit: int = 200) -> list[dict]:
        if task_id is None:
            rows = self.conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM events WHERE task_id=? ORDER BY id LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def stats(self) -> dict:
        def count(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()["n"])

        by_state = {
            r["state"]: r["n"]
            for r in self.conn.execute(
                "SELECT state, COUNT(*) AS n FROM tasks GROUP BY state"
            ).fetchall()
        }
        return {
            "accounts": count("SELECT COUNT(*) AS n FROM accounts"),
            "proxies": count("SELECT COUNT(*) AS n FROM proxies"),
            "products": count("SELECT COUNT(*) AS n FROM products"),
            "tasks": count("SELECT COUNT(*) AS n FROM tasks"),
            "orders": count("SELECT COUNT(*) AS n FROM orders"),
            "tasks_by_state": by_state,
        }
