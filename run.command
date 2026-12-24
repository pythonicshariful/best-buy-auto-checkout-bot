#!/bin/bash
# macOS double-click launcher. First run creates the venv and installs
# dependencies; later runs start straight away.
set -e
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "First run: creating virtual environment..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
  .venv/bin/python -m playwright install chromium
fi

# Create .env with a fresh master key if it does not exist, and add a
# key if .env exists without one. Without BOT_MASTER_KEY the dashboard
# refuses to save account/proxy passwords.
if [ ! -f .env ]; then
  echo "Creating .env with a new master key..."
  {
    echo "BOT_HOST=127.0.0.1"
    echo "BOT_PORT=8765"
    echo "BOT_CONCURRENCY=20"
    echo "BOT_PAYMENT_PARALLELISM=1"
    echo "BOT_DRY_RUN=1"
    echo "BOT_MASTER_KEY=$(.venv/bin/python -c \
      'from app.crypto import generate_key; print(generate_key())')"
  } > .env
  echo "Keep .env private and backed up. Losing the master key means"
  echo "stored account passwords and sessions cannot be decrypted."
elif ! grep -q '^BOT_MASTER_KEY=.' .env; then
  echo "Adding a master key to .env..."
  echo "BOT_MASTER_KEY=$(.venv/bin/python -c \
    'from app.crypto import generate_key; print(generate_key())')" >> .env
  echo "Keep .env private and backed up. Losing the master key means"
  echo "stored account passwords and sessions cannot be decrypted."
fi

# Load local settings if present (BOT_MASTER_KEY etc.)
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

echo "Dashboard: http://127.0.0.1:${BOT_PORT:-8765}"
exec .venv/bin/python -m uvicorn app.main:app \
  --host "${BOT_HOST:-127.0.0.1}" --port "${BOT_PORT:-8765}"
