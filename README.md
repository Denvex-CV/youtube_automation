# Local YouTube Automation Engine

Production-hardened local YouTube automation pipeline on Windows with SQLite persistent state, `video-use` / FFmpeg multi-shot inspection, automatic `1280x720` thumbnail generation, two-step Telegram approval, `Asia/Kolkata` 9:00 PM scheduling, and resumable YouTube Data API v3 uploads.

## Installation

Run `setup.bat` first — it asks for your **RAW Videos** folder and **Thumbnails** folder, saves them into `.env`, creates the folders, and installs Python dependencies into `.venv`:

```powershell
cd youtube-automation
.\setup.bat
```

Or set up manually:

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
copy .env.example .env
```

## Configuration (`.env`)
- `RAW_DIR=E:\Videos\RAW Videos`
- `SCHEDULED_DIR=E:\Videos\Scheduled`
- `DENIED_DIR=E:\Videos\Denied`
- `THUMB_DIR=E:\Pictures\Raw Thumnails`
- `TIMEZONE=Asia/Kolkata`
- `POST_TIME=21:00`
- `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID`
- `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_TOKEN_FILE=data/youtube-token.json`
- `ELEVENLABS_API_KEY` *(optional, for `video-use` Scribe transcription)*

## CLI Commands

```powershell
# Continuous watcher + Telegram long-polling + YouTube upload loop
.\.venv\Scripts\python.exe -m app.main run

# Scan RAW Videos and run video-use/FFmpeg inspection
.\.venv\Scripts\python.exe -m app.main scan

# Submit validated metadata JSON and generate thumbnail + send Telegram Step 1
.\.venv\Scripts\python.exe -m app.main submit-metadata <video_id> --json-file meta.json

# Upload and schedule approved videos
.\.venv\Scripts\python.exe -m app.main upload-approved

# Operations & recovery
.\.venv\Scripts\python.exe -m app.main status
.\.venv\Scripts\python.exe -m app.main failed
.\.venv\Scripts\python.exe -m app.main retry <video_id>
.\.venv\Scripts\python.exe -m app.main cancel <video_id>
```

## Database & Crash Recovery
- State is persisted in `data/automation.db` (SQLite WAL mode with migrations in `app/database/migrations/`).
- On startup, interrupted `INSPECTING` / `GENERATING_*` jobs reset safely to `DISCOVERED`, and interrupted `UPLOADING` jobs with an existing `youtube_video_id` resume at `SETTING_THUMBNAIL` without duplicating the YouTube upload.

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
