@echo off
rem Launch a real, hand-started Chrome that the bot can attach to.
rem Use this only if bot-launched browsers get stalled by bot
rem protection while pages load fine in your own Chrome.
rem
rem Chrome requires a separate profile folder for remote debugging,
rem so this uses its own profile (sign in to Best Buy in it once;
rem the sign-in is kept for next time). Your normal Chrome profile
rem and tabs are not touched.
rem
rem Then set this line in .env and restart the bot (run.bat):
rem   BOT_CDP_URL=http://127.0.0.1:9222
rem Remove that line to go back to bot-launched browsers.

set PROFILE=%USERPROFILE%\bestbuy-bot-chrome
set CHROME="%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist %CHROME% set CHROME="%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist %CHROME% set CHROME="%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not exist %CHROME% (
  echo Chrome not found in the usual places. Install Google Chrome first.
  pause
  exit /b 1
)

echo Starting Chrome with remote debugging on port 9222...
echo Profile folder: %PROFILE%
echo Keep this Chrome window open while the bot runs.
start "" %CHROME% --remote-debugging-port=9222 --user-data-dir="%PROFILE%" https://www.bestbuy.com/
