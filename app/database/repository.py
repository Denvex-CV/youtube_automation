from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.database.models import ALLOWED_TRANSITIONS, InvalidStateTransition, VideoState


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Repository:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._apply_migrations()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if conn.in_transaction:
                    conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

    def _apply_migrations(self) -> None:
        mig_dir = Path(__file__).resolve().parent / "migrations"
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                row["version"] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            for sql_file in sorted(mig_dir.glob("*.sql")):
                if sql_file.name in applied:
                    continue
                conn.executescript(sql_file.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (sql_file.name, utc_now_iso()),
                )

    def create_video(
        self,
        video_id: str,
        original_path: str,
        filename: str,
        file_size: int,
        mtime_ns: int,
        sha256: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO videos (
                    id, original_path, filename, file_size, mtime_ns, sha256,
                    state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    original_path,
                    filename,
                    file_size,
                    mtime_ns,
                    sha256,
                    VideoState.DISCOVERED.value,
                    now,
                    now,
                ),
            )
        return self.get_video(video_id)  # type: ignore[return-value]

    def get_video(self, video_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return dict(row) if row else None

    def get_by_sha256(self, sha256: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM videos WHERE sha256 = ? ORDER BY created_at DESC LIMIT 1", (sha256,)
            ).fetchone()
            return dict(row) if row else None

    def get_by_path(self, original_path: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM videos WHERE original_path = ? ORDER BY created_at DESC LIMIT 1",
                (original_path,),
            ).fetchone()
            return dict(row) if row else None

    def list_videos(self, states: list[VideoState] | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if states:
                placeholders = ",".join("?" for _ in states)
                rows = conn.execute(
                    f"SELECT * FROM videos WHERE state IN ({placeholders}) ORDER BY created_at ASC",
                    [s.value for s in states],
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM videos ORDER BY created_at ASC").fetchall()
            return [dict(r) for r in rows]

    def transition(self, video_id: str, new_state: VideoState, **updates: Any) -> dict[str, Any]:
        with self.transaction() as conn:
            row = conn.execute("SELECT state FROM videos WHERE id = ?", (video_id,)).fetchone()
            if not row:
                raise KeyError(f"Video not found: {video_id}")
            current = VideoState(row["state"])
            if new_state != current and new_state not in ALLOWED_TRANSITIONS[current]:
                raise InvalidStateTransition(f"Invalid transition {current.value} -> {new_state.value}")

            fields = {"state": new_state.value, "updated_at": utc_now_iso()}
            for k, v in updates.items():
                if isinstance(v, (dict, list)):
                    fields[k] = json.dumps(v)
                else:
                    fields[k] = v

            assignments = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE videos SET {assignments} WHERE id = ?",
                [*fields.values(), video_id],
            )
            updated = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return dict(updated)

    def update_fields(self, video_id: str, **updates: Any) -> None:
        if not updates:
            return
        fields: dict[str, Any] = {"updated_at": utc_now_iso()}
        for k, v in updates.items():
            fields[k] = json.dumps(v) if isinstance(v, (dict, list)) else v
        assignments = ", ".join(f"{k} = ?" for k in fields)
        with self.transaction() as conn:
            conn.execute(f"UPDATE videos SET {assignments} WHERE id = ?", [*fields.values(), video_id])

    def record_approval(
        self,
        video_id: str,
        step: str,
        decision: str,
        actor_chat_id: str,
        callback_token: str | None = None,
        details: str | None = None,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO approvals (video_id, step, decision, actor_chat_id, callback_token, details, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (video_id, step, decision, actor_chat_id, callback_token, details, utc_now_iso()),
            )

    def mark_callback_processed(self, callback_id: str) -> bool:
        """Returns True if callback is new, False if duplicate."""
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT 1 FROM processed_callbacks WHERE callback_id = ?", (callback_id,)
            ).fetchone()
            if existing:
                return False
            conn.execute(
                "INSERT INTO processed_callbacks (callback_id, processed_at) VALUES (?, ?)",
                (callback_id, utc_now_iso()),
            )
            return True

    def reserve_schedule_slot(self, video_id: str, slot_key: str, scheduled_at_iso: str) -> bool:
        """Atomically reserves a schedule slot; returns False on conflict."""
        with self.transaction() as conn:
            conflict = conn.execute(
                "SELECT video_id FROM schedule_slots WHERE slot_key = ? AND video_id != ?",
                (slot_key, video_id),
            ).fetchone()
            if conflict:
                return False
            conn.execute("DELETE FROM schedule_slots WHERE video_id = ?", (video_id,))
            conn.execute(
                "INSERT INTO schedule_slots (slot_key, video_id, scheduled_at_iso, created_at) VALUES (?, ?, ?, ?)",
                (slot_key, video_id, scheduled_at_iso, utc_now_iso()),
            )
            return True

    def release_schedule_slot(self, video_id: str) -> None:
        """Releases any reserved schedule slot for video_id (e.g. for immediate Public/Unlisted or Deny)."""
        with self.transaction() as conn:
            conn.execute("DELETE FROM schedule_slots WHERE video_id = ?", (video_id,))

    def get_reserved_slots(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT slot_key FROM schedule_slots").fetchall()
            return {r["slot_key"] for r in rows}

    def recover_interrupted(self) -> list[str]:
        """Reconciles mid-flight states after an unexpected shutdown."""
        recovered: list[str] = []
        with self.transaction() as conn:
            rows = conn.execute("SELECT id, state, youtube_video_id, thumbnail_attached FROM videos").fetchall()
            for row in rows:
                vid = row["id"]
                st = VideoState(row["state"])
                if st in {
                    VideoState.WAITING_FOR_FILE_STABILITY,
                    VideoState.INSPECTING,
                    VideoState.GENERATING_METADATA,
                    VideoState.GENERATING_THUMBNAIL,
                }:
                    conn.execute(
                        "UPDATE videos SET state = ?, updated_at = ? WHERE id = ?",
                        (VideoState.DISCOVERED.value, utc_now_iso(), vid),
                    )
                    recovered.append(vid)
                elif st in {VideoState.UPLOADING, VideoState.UPLOAD_PROCESSING, VideoState.SETTING_THUMBNAIL}:
                    target = (
                        VideoState.SETTING_THUMBNAIL
                        if row["youtube_video_id"] and not row["thumbnail_attached"]
                        else VideoState.RECOVERY_REQUIRED
                    )
                    conn.execute(
                        "UPDATE videos SET state = ?, last_error = ?, updated_at = ? WHERE id = ?",
                        (target.value, f"Recovered after interruption from {st.value}", utc_now_iso(), vid),
                    )
                    recovered.append(vid)
        return recovered
