from __future__ import annotations

import uuid
from pathlib import Path

from app.config import AppConfig
from app.database.models import VideoState
from app.database.repository import Repository
from app.scanner.validator import (
    SUPPORTED_EXTENSIONS,
    compute_sha256,
    is_safe_child_path,
    probe_video,
    wait_for_file_stability,
)


ACTIVE_REVIEW_STATES: list[VideoState] = [
    VideoState.DISCOVERED,
    VideoState.WAITING_FOR_FILE_STABILITY,
    VideoState.INSPECTING,
    VideoState.GENERATING_METADATA,
    VideoState.GENERATING_THUMBNAIL,
    VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
    VideoState.WAITING_FOR_VIDEO_APPROVAL,
    VideoState.WAITING_FOR_CUSTOM_SCHEDULE,
    VideoState.WAITING_FOR_VISIBILITY,
]


def _clear_orphaned_reviews(repo: Repository) -> list[dict]:
    """Expires active-review records whose source file was manually deleted so queue cannot deadlock."""
    still_active: list[dict] = []
    for rec in repo.list_videos(ACTIVE_REVIEW_STATES):
        if Path(rec["original_path"]).exists():
            still_active.append(rec)
        else:
            repo.release_schedule_slot(rec["id"])
            repo.transition(
                rec["id"],
                VideoState.FAILED,
                last_error="Source video file missing; cleared active queue slot",
            )
    return still_active


def scan_raw_folder(cfg: AppConfig, repo: Repository, stability_seconds: float | None = None) -> list[dict]:
    """Discovers at most ONE new video in RAW_DIR when no video is currently awaiting approval."""
    cfg.ensure_dirs()
    still_active = _clear_orphaned_reviews(repo)
    # Any video beyond DISCOVERED blocks starting another; DISCOVERED itself resumes here
    blocking = [r for r in still_active if r["state"] != VideoState.DISCOVERED.value]
    if blocking:
        return []

    wait_sec = cfg.stability_seconds if stability_seconds is None else stability_seconds
    discovered: list[dict] = []

    resumable = [Path(r["original_path"]) for r in still_active if r["state"] == VideoState.DISCOVERED.value]
    if resumable:
        candidates = [p for p in resumable if p.is_file() and is_safe_child_path(cfg.raw_dir, p)][:1]
    else:
        candidates = sorted(
            p for p in cfg.raw_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS and is_safe_child_path(cfg.raw_dir, p)
        )

    for path in candidates:
        existing_path = repo.get_by_path(str(path))
        if existing_path and existing_path["state"] not in {VideoState.FAILED.value, VideoState.DISCOVERED.value}:
            continue

        if not wait_for_file_stability(path, stability_seconds=wait_sec, poll_interval=0.5):
            continue

        sha = compute_sha256(path)
        dup = repo.get_by_sha256(sha)
        if dup and dup["state"] in {
            VideoState.SCHEDULED.value,
            VideoState.APPROVED.value,
            VideoState.UPLOADING.value,
            VideoState.WAITING_FOR_THUMBNAIL_APPROVAL.value,
            VideoState.WAITING_FOR_VIDEO_APPROVAL.value,
            VideoState.WAITING_FOR_CUSTOM_SCHEDULE.value,
            VideoState.WAITING_FOR_VISIBILITY.value,
        }:
            continue

        st = path.stat()
        vid = existing_path["id"] if existing_path else uuid.uuid4().hex[:12]
        if not existing_path:
            repo.create_video(
                video_id=vid,
                original_path=str(path),
                filename=path.name,
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                sha256=sha,
            )
            repo.transition(vid, VideoState.WAITING_FOR_FILE_STABILITY)
        else:
            repo.transition(vid, VideoState.DISCOVERED, sha256=sha, file_size=st.st_size, mtime_ns=st.st_mtime_ns)
            repo.transition(vid, VideoState.WAITING_FOR_FILE_STABILITY)

        try:
            probe = probe_video(path)
            rec = repo.transition(
                vid,
                VideoState.INSPECTING,
                probe_json={
                    "duration": probe.duration,
                    "width": probe.width,
                    "height": probe.height,
                    "fps": probe.fps,
                    "has_audio": probe.has_audio,
                    "codec_name": probe.codec_name,
                    "file_size": probe.file_size,
                },
            )
            discovered.append(rec)
            # One video at a time: stop until this video gets approved/denied
            break
        except Exception as exc:
            repo.transition(vid, VideoState.FAILED, last_error=f"Validation failed: {exc}")

    return discovered
