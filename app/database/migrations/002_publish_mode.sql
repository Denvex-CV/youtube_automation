ALTER TABLE videos ADD COLUMN publish_mode TEXT NOT NULL DEFAULT 'scheduled';
ALTER TABLE videos ADD COLUMN telegram_visibility_msg_id INTEGER;
