"""Easy-use entry points: TEST.bat + dashboard guest test card.

Static checks only (no Windows/batch execution here): the files a
non-technical user touches must keep the one-click contract —
double-click works from anywhere, dry-run is locked on, and the
result is shown in plain PASS/BLOCKED words.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8", errors="ignore")


def test_test_bat_double_click_contract():
    bat = _read("TEST.bat")
    # Works from anywhere, not just inside the folder.
    assert 'cd /d "%~dp0"' in bat
    # Reuses run.bat for setup + server start (no duplicated setup).
    assert "run.bat" in bat
    # Waits for the server instead of failing immediately.
    assert "/health" in bat
    # Runs the guest dry-run and keeps the window open.
    assert "guest_dryrun.py" in bat
    assert "pause" in bat.lower()
    # Plain result words.
    assert "PASS" in bat and "BLOCKED" in bat
    # CRLF line endings (Windows batch requirement).
    raw = (ROOT / "TEST.bat").read_bytes()
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_dashboard_guest_test_card():
    html = _read("app/static/index.html")
    assert 'id="guest-test-form"' in html
    assert 'value="1498843"' in html
    assert 'id="guest-test-fulfillment"' in html
    assert "Run guest dry-run test" in html
    # Card sits above the stats/existing panels.
    assert html.index('id="guest-test-form"') < html.index('id="stats"')


def test_dashboard_guest_test_is_dry_run_locked():
    js = _read("app/static/app.js")
    start = js.index("guest-test-form")
    handler = js[start:js.index("refresh();", start)]
    assert '"/api/checkout"' in handler
    assert "dry_run: true" in handler
    assert "dry_run: false" not in handler
    assert "max_price: 30" in handler
    assert 'checkout_mode: "guest"' in handler
    assert "PASS" in handler and "BLOCKED" in handler
    # Polls the status endpoint for the live log.
    assert "/api/checkout/${taskId}" in handler


def test_readme_leads_with_test_bat():
    readme = _read("README.md")
    assert "Easiest way to test (Windows)" in readme
    assert "Double-click `TEST.bat`" in readme
    # Easiest way comes before install/API detail.
    assert readme.index("TEST.bat") < readme.index("## Install")
    assert readme.index("TEST.bat") < readme.index("## API for your site")
