@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

echo ==================================================
echo   Local YouTube Automation - First-Time Setup
echo ==================================================
echo.

set /p "USER_RAW_DIR=Enter your RAW Videos folder path (e.g. D:\Videos\RAW Videos): "
if defined USER_RAW_DIR set "USER_RAW_DIR=%USER_RAW_DIR:"=%"
if "%USER_RAW_DIR%"=="" set "USER_RAW_DIR=%~dp0RAW Videos"

set /p "USER_THUMB_DIR=Enter your Raw Thumbnails folder path (e.g. D:\Pictures\Raw Thumbnails): "
if defined USER_THUMB_DIR set "USER_THUMB_DIR=%USER_THUMB_DIR:"=%"
if "%USER_THUMB_DIR%"=="" set "USER_THUMB_DIR=%~dp0thumbnails"

set /p "USER_SCHED_DIR=Enter your Scheduled Videos folder path (e.g. D:\Videos\Scheduled): "
if defined USER_SCHED_DIR set "USER_SCHED_DIR=%USER_SCHED_DIR:"=%"
if "%USER_SCHED_DIR%"=="" set "USER_SCHED_DIR=%~dp0Scheduled"

set /p "USER_DENIED_DIR=Enter your Denied Videos folder path (e.g. D:\Videos\Denied): "
if defined USER_DENIED_DIR set "USER_DENIED_DIR=%USER_DENIED_DIR:"=%"
if "%USER_DENIED_DIR%"=="" set "USER_DENIED_DIR=%~dp0Denied"

set /p "USER_ACCEPTED_DIR=Enter your Accepted Videos folder path (e.g. D:\Videos\Accepted): "
if defined USER_ACCEPTED_DIR set "USER_ACCEPTED_DIR=%USER_ACCEPTED_DIR:"=%"
if "%USER_ACCEPTED_DIR%"=="" set "USER_ACCEPTED_DIR=%~dp0Accepted"

if not exist ".env" copy ".env.example" ".env" >nul

powershell -NoProfile -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$inputs = [ordered]@{ RAW_DIR=$env:USER_RAW_DIR; THUMB_DIR=$env:USER_THUMB_DIR; SCHEDULED_DIR=$env:USER_SCHED_DIR; DENIED_DIR=$env:USER_DENIED_DIR; ACCEPTED_DIR=$env:USER_ACCEPTED_DIR };" ^
  "$resolved = [ordered]@{};" ^
  "$seen = @{};" ^
  "foreach ($k in $inputs.Keys) {" ^
  "  $raw = $inputs[$k].Trim();" ^
  "  if (-not $raw) { Write-Error \"$k cannot be empty.\"; exit 1 };" ^
  "  try { $full = [System.IO.Path]::GetFullPath($raw) } catch { Write-Error \"Invalid path for $k ('$raw'): $_\"; exit 1 };" ^
  "  if (Test-Path -LiteralPath $full -PathType Leaf) { Write-Error \"$k points to a file instead of a folder: $full\"; exit 1 };" ^
  "  $norm = $full.TrimEnd('\').ToLowerInvariant();" ^
  "  if ($seen.ContainsKey($norm)) { Write-Error \"Conflicting folder paths: $($seen[$norm]) and $k both point to '$full'. Please use distinct folders.\"; exit 1 };" ^
  "  $seen[$norm] = $k;" ^
  "  $resolved[$k] = $full;" ^
  "};" ^
  "foreach ($k in $resolved.Keys) {" ^
  "  $dir = $resolved[$k];" ^
  "  try { if (-not (Test-Path -LiteralPath $dir -PathType Container)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null } } catch { Write-Error \"Failed to create $k ('$dir'): $_\"; exit 1 };" ^
  "};" ^
  "$envPath = Join-Path '%~dp0' '.env';" ^
  "$lines = Get-Content -LiteralPath $envPath -Encoding UTF8;" ^
  "$written = @{};" ^
  "$out = foreach ($l in $lines) {" ^
  "  $matched = $false;" ^
  "  foreach ($k in $resolved.Keys) {" ^
  "    if ($l -match \"^$k=\") {" ^
  "      if (-not $written.ContainsKey($k)) { \"$k=$($resolved[$k])\"; $written[$k] = $true };" ^
  "      $matched = $true; break;" ^
  "    }" ^
  "  };" ^
  "  if (-not $matched) { $l }" ^
  "};" ^
  "foreach ($k in $resolved.Keys) { if (-not $written.ContainsKey($k)) { $out += \"$k=$($resolved[$k])\" } };" ^
  "[System.IO.File]::WriteAllLines($envPath, [string[]]$out, (New-Object System.Text.UTF8Encoding($false)))"

if errorlevel 1 (
  echo.
  echo Setup failed due to invalid or conflicting folder paths. Please re-run setup.bat.
  pause
  exit /b 1
)

echo.
echo Saved folder paths to .env:
echo   RAW_DIR       = %USER_RAW_DIR%
echo   THUMB_DIR     = %USER_THUMB_DIR%
echo   SCHEDULED_DIR = %USER_SCHED_DIR%
echo   DENIED_DIR    = %USER_DENIED_DIR%
echo   ACCEPTED_DIR  = %USER_ACCEPTED_DIR%
echo.

if not exist ".venv\Scripts\python.exe" (
  echo Creating Python virtual environment and installing dependencies...
  python -m venv .venv
  .\.venv\Scripts\pip.exe install -r requirements.txt
)

if exist "dotnet\TelegramFastPoller\TelegramFastPoller.csproj" (
  where dotnet >nul 2>&1
  if not errorlevel 1 (
    echo Building C# HTTP/2 TelegramFastPoller...
    dotnet build "dotnet\TelegramFastPoller\TelegramFastPoller.csproj" -c Release --nologo -v q
    if errorlevel 1 echo Warning: Could not build TelegramFastPoller; Python keep-alive fallback will be used.
  )
)

echo.
echo Setup complete! Next: fill in your Telegram and YouTube OAuth keys in .env, then run:
echo   .\.venv\Scripts\python.exe -m app.main run
pause
