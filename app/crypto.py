"""Encryption for stored secrets (account / IMAP / proxy passwords,
browser storage_state). PayPal passwords are never stored at all.

The master key lives outside the database: BOT_MASTER_KEY env var for the
skeleton, macOS Keychain in the packaged build.
"""
from __future__ import annotations

import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


def generate_key() -> str:
    return Fernet.generate_key().decode()


class SecretBox:
    def __init__(self, key: str):
        try:
            self._fernet = Fernet(key.strip().encode())
        except (ValueError, TypeError) as exc:
            raise ValueError(
                "BOT_MASTER_KEY in .env is not a valid Fernet key. "
                "Delete the BOT_MASTER_KEY line from .env and restart "
                "with run.bat / run.command to generate a fresh one "
                "(secrets saved with the old key must be re-entered)."
            ) from exc

    @classmethod
    def from_settings(cls, settings) -> "SecretBox | None":
        if not settings.master_key:
            return None
        return cls(settings.master_key)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise ValueError("cannot decrypt secret (wrong master key?)") from exc

    def encrypt_json(self, data: Any) -> str:
        return self.encrypt(json.dumps(data, separators=(",", ":")))

    def decrypt_json(self, token: str) -> Any:
        return json.loads(self.decrypt(token))
