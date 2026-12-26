"""Runtime settings, loaded from environment variables.

Everything runs locally on the client's MacBook. The dashboard binds to
127.0.0.1 only and must never be exposed to the network.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8765
    db_path: Path = BASE_DIR / "data" / "bot.db"
    log_dir: Path = BASE_DIR / "logs"
    # Browser tasks running at the same time. Final value comes from a
    # benchmark on the client's Mac (RAM), not from the 5,000 account count.
    concurrency: int = 20
    # PayPal confirmations running at the same time (same PayPal account).
    payment_parallelism: int = 1
    # Dry-run is the default: walk to cart/checkout, never pay.
    dry_run_default: bool = True
    # Fernet key for encrypting stored secrets. Generate with:
    #   python -c "from app.crypto import generate_key; print(generate_key())"
    master_key: str | None = None
    # Optional local API token; when set, dashboard API requires it.
    api_token: str | None = None
    # Headed by default (operator 2026-12-26): the Chrome window
    # opens visibly so he can watch/guide the bot. Set
    # BOT_HEADLESS=1 only on a server with no display.
    headless: bool = False
    # "chrome" uses the installed Google Chrome (far less likely
    # to be stalled by bot protection than bundled Chromium);
    # empty string forces Playwright's bundled Chromium.
    browser_channel: str = "chrome"
    # When True a task without an available proxy fails instead of
    # running on the local IP.
    require_proxy: bool = False
    step_timeout_seconds: int = 30
    queue_timeout_seconds: int = 900
    # Sign-in page used by the dashboard "Test login" button.
    signin_url: str = "https://www.bestbuy.com/identity/signin"
    # Optional: attach to a manually launched real Chrome over CDP
    # (e.g. http://127.0.0.1:9222) instead of launching a browser.
    # Fallback for when bot-launched browsers are stalled by bot
    # protection but the same page loads in a hand-launched Chrome
    # (live 2026-12-17, 11 dry-runs). Empty = launch our own browser.
    cdp_url: str | None = None
    checkout_probe: bool = False
    # Reusable on-disk Chrome profiles for guest checkout. A fresh
    # ephemeral profile is what Best Buy stalls on product pages
    # (live 2026-12-26: homepage ok, product goto 20s timeout x3);
    # aged profiles that keep their bot-protection cookies load.
    # Guest tasks beyond this count wait for a free profile.
    # 0 = old ephemeral behaviour.
    guest_profiles: int = 4

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            host=os.getenv("BOT_HOST", "127.0.0.1"),
            port=int(os.getenv("BOT_PORT", "8765")),
            db_path=Path(os.getenv("BOT_DB_PATH", str(BASE_DIR / "data" / "bot.db"))),
            log_dir=Path(os.getenv("BOT_LOG_DIR", str(BASE_DIR / "logs"))),
            concurrency=int(os.getenv("BOT_CONCURRENCY", "20")),
            payment_parallelism=int(os.getenv("BOT_PAYMENT_PARALLELISM", "1")),
            dry_run_default=os.getenv("BOT_DRY_RUN", "1") not in ("0", "false", "False"),
            master_key=os.getenv("BOT_MASTER_KEY") or None,
            api_token=os.getenv("BOT_API_TOKEN") or None,
            headless=os.getenv("BOT_HEADLESS", "0") not in ("0", "false", "False"),
            browser_channel=os.getenv("BOT_BROWSER_CHANNEL", "chrome"),
            require_proxy=os.getenv("BOT_REQUIRE_PROXY", "0") in ("1", "true", "True"),
            step_timeout_seconds=int(os.getenv("BOT_STEP_TIMEOUT", "30")),
            queue_timeout_seconds=int(os.getenv("BOT_QUEUE_TIMEOUT", "900")),
            signin_url=os.getenv(
                "BOT_SIGNIN_URL", "https://www.bestbuy.com/identity/signin"),
            cdp_url=os.getenv("BOT_CDP_URL") or None,
            checkout_probe=os.getenv("BOT_CHECKOUT_PROBE") == "1",
            guest_profiles=int(os.getenv("BOT_GUEST_PROFILES", "4")),
        )
