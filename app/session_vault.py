"""Per-account browser session storage.

A full Chromium profile per account would need hundreds of GB at 5,000
accounts. Instead each account's cookies + localStorage (Playwright
storage_state, a few KB) is encrypted into the database and injected
into a fresh browser context when a task runs.
"""
from __future__ import annotations

from .crypto import SecretBox
from .db import Database


class SessionVault:
    def __init__(self, db: Database, box: SecretBox):
        self.db = db
        self.box = box

    def save(self, account_id: int, storage_state: dict,
             status: str = "valid") -> None:
        self.db.save_storage_state(
            account_id, self.box.encrypt_json(storage_state), status=status)

    def load(self, account_id: int) -> dict | None:
        row = self.db.conn.execute(
            "SELECT storage_state_enc FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
        if not row or not row["storage_state_enc"]:
            return None
        return self.box.decrypt_json(row["storage_state_enc"])

    def mark_expired(self, account_id: int) -> None:
        self.db.conn.execute(
            "UPDATE accounts SET session_status='expired' WHERE id=?", (account_id,)
        )
        self.db.conn.commit()
