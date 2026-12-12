@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Python virtual environment not found. Please run setup.bat first.
  pause
  exit /b 1
)
echo Starting Local YouTube Automation Engine (C# HTTP/2 Telegram listener + scanner + uploader)...
echo Press Ctrl+C to stop cleanly.
.\.venv\Scripts\python.exe -m app.main run
pause
