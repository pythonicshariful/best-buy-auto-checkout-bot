@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title Best Buy Bot

rem --- Find Python (py launcher first, then python on PATH) ---
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python was not found.
  echo Install Python 3.11 or newer from https://www.python.org/downloads/
  echo During setup, tick "Add python.exe to PATH", then run this file again.
  pause
  exit /b 1
)

rem --- First run: create venv and install everything ---
if not exist ".venv\Scripts\python.exe" (
  echo First run: creating virtual environment...
  %PY% -m venv .venv
  if errorlevel 1 goto :fail
  .venv\Scripts\python.exe -m pip install --upgrade pip
  if errorlevel 1 goto :fail
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  if errorlevel 1 goto :fail
  echo Installing Chromium for Playwright...
  .venv\Scripts\python.exe -m playwright install chromium
  if errorlevel 1 goto :fail
)

rem --- Create .env with a fresh master key if it does not exist ---
if not exist ".env" (
  echo Creating .env with a new master key...
  for /f "delims=" %%K in ('.venv\Scripts\python.exe -c "from app.crypto import generate_key; print(generate_key())"') do set "NEW_KEY=%%K"
  > .env echo BOT_HOST=127.0.0.1
  >> .env echo BOT_PORT=8765
  >> .env echo BOT_CONCURRENCY=20
  >> .env echo BOT_PAYMENT_PARALLELISM=1
  >> .env echo BOT_DRY_RUN=1
  >> .env echo BOT_HEADLESS=0
  >> .env echo BOT_KEEP_TAB_OPEN=1
  >> .env echo BOT_MASTER_KEY=!NEW_KEY!
  echo Keep .env private and backed up. Losing the master key means
  echo stored account passwords and sessions cannot be decrypted.
)

rem --- If .env exists but has no master key, add one ---
findstr /b /r "BOT_MASTER_KEY=." ".env" >nul 2>nul
if errorlevel 1 (
  echo Adding a master key to .env...
  for /f "delims=" %%K in ('.venv\Scripts\python.exe -c "from app.crypto import generate_key; print(generate_key())"') do set "NEW_KEY=%%K"
  >> .env echo BOT_MASTER_KEY=!NEW_KEY!
  echo Keep .env private and backed up. Losing the master key means
  echo stored account passwords and sessions cannot be decrypted.
)

rem --- Load .env into this window ---
for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
  if not "%%A"=="" set "%%A=%%B"
)
if not defined BOT_PORT set "BOT_PORT=8765"
if not defined BOT_HOST set "BOT_HOST=127.0.0.1"

rem --- Validate the master key; repair .env if it is missing/invalid ---
rem (An invalid key crashes the app at startup. This can happen if an
rem older launcher wrote a broken key line into .env.)
.venv\Scripts\python.exe -c "import os; from cryptography.fernet import Fernet; Fernet(os.environ['BOT_MASTER_KEY'].encode())" >nul 2>nul
if errorlevel 1 (
  echo Master key in .env is missing or invalid - generating a fresh one...
  findstr /v /b "BOT_MASTER_KEY=" ".env" > ".env.tmp" 2>nul
  move /y ".env.tmp" ".env" >nul
  for /f "delims=" %%K in ('.venv\Scripts\python.exe -c "from app.crypto import generate_key; print(generate_key())"') do set "NEW_KEY=%%K"
  >> .env echo BOT_MASTER_KEY=!NEW_KEY!
  set "BOT_MASTER_KEY=!NEW_KEY!"
  echo New master key saved to .env - keep that file private and backed up.
  echo Note: secrets saved with an older key cannot be decrypted with
  echo the new one and must be re-entered.
)

rem --- Warn early if something already uses the dashboard port ---
netstat -ano | findstr /r /c:":%BOT_PORT% .*LISTENING" >nul 2>nul
if not errorlevel 1 (
  echo.
  echo WARNING: port %BOT_PORT% is already in use.
  echo The bot may already be running in another window.
  echo Close that window first, or change BOT_PORT in .env.
  echo Trying to start anyway - if it fails, the error stays below.
)

echo.
echo Dashboard: http://127.0.0.1:%BOT_PORT%
echo Keep this window open while the bot runs. Press Ctrl+C to stop.
echo.
start "" "http://127.0.0.1:%BOT_PORT%"
.venv\Scripts\python.exe -m uvicorn app.main:app --host %BOT_HOST% --port %BOT_PORT%
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if "%EXIT_CODE%"=="0" (
  echo Bot stopped normally.
) else (
  echo Bot stopped with error code %EXIT_CODE%.
  echo Read the error above this line - it explains what went wrong.
  echo Common causes: port %BOT_PORT% already in use by an older copy,
  echo a broken .env value, or a missing package. Screenshot this
  echo window if you need help.
)
echo.
pause
exit /b %EXIT_CODE%

:fail
echo.
echo Setup failed. Read the error above, fix it, then run this file again.
echo Common causes: no internet, antivirus blocking pip, or Python not on PATH.
pause
exit /b 1
