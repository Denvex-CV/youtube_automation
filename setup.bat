@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo ==================================================
echo   Local YouTube Automation - First-Time Setup
echo ==================================================
echo.

set /p "USER_RAW_DIR=Enter your RAW Videos folder path (e.g. D:\Videos\RAW Videos): "
if "%USER_RAW_DIR%"=="" set "USER_RAW_DIR=%~dp0RAW Videos"

set /p "USER_THUMB_DIR=Enter your Raw Thumbnails folder path (e.g. D:\Pictures\Raw Thumbnails): "
if "%USER_THUMB_DIR%"=="" set "USER_THUMB_DIR=%~dp0thumbnails"

for %%I in ("%USER_RAW_DIR%\..") do set "VIDEO_PARENT=%%~fI"
set "USER_SCHED_DIR=%VIDEO_PARENT%\Scheduled"
set "USER_DENIED_DIR=%VIDEO_PARENT%\Denied"

if not exist "%USER_RAW_DIR%" mkdir "%USER_RAW_DIR%"
if not exist "%USER_SCHED_DIR%" mkdir "%USER_SCHED_DIR%"
if not exist "%USER_DENIED_DIR%" mkdir "%USER_DENIED_DIR%"
if not exist "%USER_THUMB_DIR%" mkdir "%USER_THUMB_DIR%"

if not exist ".env" copy ".env.example" ".env" >nul

powershell -NoProfile -Command ^
  "$envPath = Join-Path '%~dp0' '.env';" ^
  "$lines = Get-Content $envPath;" ^
  "$updates = @{ RAW_DIR='%USER_RAW_DIR%'; SCHEDULED_DIR='%USER_SCHED_DIR%'; DENIED_DIR='%USER_DENIED_DIR%'; THUMB_DIR='%USER_THUMB_DIR%' };" ^
  "$out = foreach ($l in $lines) { $matched=$false; foreach ($k in $updates.Keys) { if ($l -match \"^$k=\") { \"$k=$($updates[$k])\"; $matched=$true; break } }; if (-not $matched) { $l } };" ^
  "foreach ($k in $updates.Keys) { if (-not ($out -match \"^$k=\")) { $out += \"$k=$($updates[$k])\" } };" ^
  "$out | Set-Content -Encoding UTF8 $envPath"

echo.
echo Saved folder paths to .env:
echo   RAW_DIR       = %USER_RAW_DIR%
echo   SCHEDULED_DIR = %USER_SCHED_DIR%
echo   DENIED_DIR    = %USER_DENIED_DIR%
echo   THUMB_DIR     = %USER_THUMB_DIR%
echo.

if not exist ".venv\Scripts\python.exe" (
  echo Creating Python virtual environment and installing dependencies...
  python -m venv .venv
  .\.venv\Scripts\pip.exe install -r requirements.txt
)

echo.
echo Setup complete! Next: fill in your Telegram and YouTube OAuth keys in .env, then run:
echo   .\.venv\Scripts\python.exe -m app.main run
pause
