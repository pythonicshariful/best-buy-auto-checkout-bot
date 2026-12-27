@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title Best Buy Bot - Guest Test

echo ============================================
echo   Best Buy Bot - Guest Checkout Test
echo   This is a DRY-RUN test. No order will be placed.
echo   No order will be placed. No payment.
echo ============================================
echo.

rem --- Port: default 8765, or BOT_PORT from .env if set ---
set "BOT_PORT=8765"
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if "%%A"=="BOT_PORT" if not "%%B"=="" set "BOT_PORT=%%B"
  )
)

rem --- Is the server already running? ---
call :check_health
if not errorlevel 1 goto :server_ready

rem --- Not running: start it (run.bat also does first-time setup) ---
if not exist ".venv\Scripts\python.exe" (
  echo First-time setup is running, this takes a while...
  echo First-time setup is running. Please wait,
  echo do not close any window.
) else (
  echo Starting the bot server...
)
echo.
start "Best Buy Bot Server" /min "%CD%\run.bat"

rem --- Wait for the server (setup can take several minutes) ---
set /a TRIES=0
:wait_loop
timeout /t 2 /nobreak >nul
call :check_health
if not errorlevel 1 goto :server_ready
set /a TRIES+=1
if !TRIES! GEQ 300 goto :server_timeout
rem Print a waiting note every ~30 seconds
set /a MOD=!TRIES! %% 15
if !MOD! EQU 0 echo Still waiting for the server...
goto :wait_loop

:server_timeout
echo.
echo The server did not start in time.
echo Open the minimized bot window and
echo send a screenshot of any error you see there.
echo.
pause
exit /b 1

:server_ready
echo Server is ready. Starting the guest dry-run test...
echo A Chrome window may open - please do not close it.
echo.
".venv\Scripts\python.exe" "scripts\guest_dryrun.py" --port %BOT_PORT%
set "TEST_EXIT=%ERRORLEVEL%"
echo.
if "%TEST_EXIT%"=="0" (
  echo ============================================
  echo   PASS - Test succeeded!
  echo   The bot reached checkout and stopped before
  echo   Place order. No order was placed.
  echo ============================================
) else (
  echo ============================================
  echo   BLOCKED - The test got stuck somewhere.
  echo   Send a screenshot of this whole window.
  echo ============================================
)
echo.
echo The server keeps running. Dashboard: http://127.0.0.1:%BOT_PORT%
echo To stop it, close the minimized bot window.
echo.
pause
exit /b %TEST_EXIT%

rem --- Subroutine: exit 0 if /health answers, else exit 1 ---
:check_health
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1]+'/health',timeout=2)" %BOT_PORT% >nul 2>nul
  exit /b %ERRORLEVEL%
)
curl.exe -s -f --max-time 2 "http://127.0.0.1:%BOT_PORT%/health" >nul 2>nul
exit /b %ERRORLEVEL%
