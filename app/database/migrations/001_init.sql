CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    original_path TEXT NOT NULL,
    filename TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT,
    state TEXT NOT NULL,
    video_type TEXT,
    probe_json TEXT,
    inspection_json TEXT,
    metadata_json TEXT,
    thumbnail_path TEXT,
    thumbnail_version INTEGER NOT NULL DEFAULT 0,
    thumbnail_approved INTEGER NOT NULL DEFAULT 0,
    video_approved INTEGER NOT NULL DEFAULT 0,
    telegram_thumb_msg_id INTEGER,
    telegram_video_msg_id INTEGER,
    scheduled_at_iso TEXT,
    scheduled_date TEXT,
    scheduled_time TEXT,
    schedule_manual INTEGER NOT NULL DEFAULT 0,
    youtube_video_id TEXT,
    upload_session_uri TEXT,
    upload_bytes_sent INTEGER NOT NULL DEFAULT 0,
    thumbnail_attached INTEGER NOT NULL DEFAULT 0,
    archived_path TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_videos_sha256 ON videos(sha256);
CREATE INDEX IF NOT EXISTS idx_videos_state ON videos(state);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    step TEXT NOT NULL,
    decision TEXT NOT NULL,
    actor_chat_id TEXT NOT NULL,
    callback_token TEXT,
    details TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(video_id) REFERENCES videos(id)
);

CREATE TABLE IF NOT EXISTS schedule_slots (
    slot_key TEXT PRIMARY KEY,
    video_id TEXT NOT NULL UNIQUE,
    scheduled_at_iso TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(video_id) REFERENCES videos(id)
);

CREATE TABLE IF NOT EXISTS processed_callbacks (
    callback_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);
