from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from app.ai.metadata import MetadataValidationError, validate_metadata
from app.ai.thumbnail import generate_thumbnail
from app.config import AppConfig, load_config
from app.database.models import VideoState
from app.database.repository import Repository
from app.recovery.recovery_manager import run_startup_recovery
from app.scanner.validator import compute_sha256
from app.scanner.watcher import ACTIVE_REVIEW_STATES, scan_raw_folder
from app.storage.file_manager import safe_move_file
from app.telegram.approvals import handle_telegram_update, send_thumbnail_step
from app.telegram.bot import TelegramBot
from app.telegram.fast_bridge import CSharpTelegramBridge, find_or_build_poller
from app.video.inspector import inspect_video
from app.youtube.auth import get_access_token
from app.youtube.thumbnails import set_youtube_thumbnail
from app.youtube.uploader import list_scheduled_slots_on_youtube, resumable_upload


def setup_logging(logs_dir: Path) -> logging.Logger:
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("yt_auto")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(logs_dir / "automation.log", encoding="utf-8")
        fh.setFormatter(fmt)
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        logger.addHandler(fh)
        logger.addHandler(sh)
    return logger


def process_inspections(cfg: AppConfig, repo: Repository, logger: logging.Logger) -> list[dict[str, Any]]:
    already_waiting = repo.list_videos(
        [
            VideoState.GENERATING_METADATA,
            VideoState.GENERATING_THUMBNAIL,
            VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
            VideoState.WAITING_FOR_VIDEO_APPROVAL,
            VideoState.WAITING_FOR_CUSTOM_SCHEDULE,
            VideoState.WAITING_FOR_VISIBILITY,
        ]
    )
    if already_waiting:
        return []

    ready_for_meta: list[dict[str, Any]] = []
    for video in repo.list_videos([VideoState.INSPECTING])[:1]:
        vid = video["id"]
        try:
            probe = json.loads(video["probe_json"])
            work_dir = cfg.data_dir / "inspect" / vid
            insp = inspect_video(Path(video["original_path"]), probe, cfg, work_dir)
            updated = repo.transition(
                vid,
                VideoState.GENERATING_METADATA,
                video_type=insp["video_type"],
                inspection_json=insp,
            )
            ready_for_meta.append(updated)
            logger.info("Inspected %s (%s): filmstrip=%s", vid, insp["video_type"], insp.get("filmstrip_path"))
        except Exception as exc:
            logger.error("Inspection failed for %s: %s", vid, exc)
            repo.transition(vid, VideoState.FAILED, last_error=str(exc))
    return ready_for_meta


def submit_metadata_for_video(
    cfg: AppConfig,
    repo: Repository,
    video_id: str,
    raw_meta: dict[str, Any],
    send_telegram: bool = True,
) -> dict[str, Any]:
    video = repo.get_video(video_id)
    if not video:
        raise KeyError(f"Video not found: {video_id}")
    if VideoState(video["state"]) != VideoState.GENERATING_METADATA:
        raise ValueError(f"Video {video_id} is in state {video['state']}, expected GENERATING_METADATA")

    validated = validate_metadata(
        raw_meta,
        video_type=video.get("video_type") or "long",
        made_for_kids_policy=cfg.made_for_kids,
    )
    repo.transition(video_id, VideoState.GENERATING_THUMBNAIL, metadata_json=validated)

    insp = json.loads(video["inspection_json"])
    raw_frames = insp.get("candidate_frames") or []
    picks = validated.get("thumbnail_frames") or []
    frames = [raw_frames[i] for i in picks if 0 <= i < len(raw_frames)] or raw_frames
    vtype = video.get("video_type") or insp.get("video_type") or "long"
    thumb_path = generate_thumbnail(
        video_id=video_id,
        version=1,
        candidate_frames=frames,
        headline=validated["thumbnail_headline"],
        thumb_dir=cfg.thumb_dir,
        video_type=vtype,
        custom_thumbnail_path=validated.get("custom_thumbnail_path") or None,
        thumbnail_style=validated.get("thumbnail_style") or "auto",
        thumbnail_prompt=validated.get("thumbnail_prompt") or "",
        thumbnail_badge=validated.get("thumbnail_badge") or "",
        thumbnail_accent=validated.get("thumbnail_accent") or "",
        overlay_text=bool(validated.get("thumbnail_overlay_text", True)),
        cloudflare_account_id=cfg.cloudflare_account_id,
        cloudflare_api_token=cfg.cloudflare_api_token,
        hf_token=cfg.hf_token,
    )
    updated = repo.transition(
        video_id,
        VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
        thumbnail_path=str(thumb_path),
        thumbnail_version=1,
    )
    if send_telegram and cfg.telegram_bot_token and cfg.telegram_chat_id:
        bot = TelegramBot(cfg.telegram_bot_token, cfg.telegram_chat_id)
        try:
            send_thumbnail_step(bot, repo, updated)
        finally:
            bot.close()
    return updated


def upload_and_schedule_ready(
    cfg: AppConfig,
    repo: Repository,
    logger: logging.Logger,
    bot: TelegramBot | None = None,
) -> None:
    owns_bot = bot is None and bool(cfg.telegram_bot_token and cfg.telegram_chat_id)
    if owns_bot:
        bot = TelegramBot(cfg.telegram_bot_token, cfg.telegram_chat_id)
    try:
        ready = repo.list_videos([VideoState.APPROVED, VideoState.SETTING_THUMBNAIL])
        if not ready:
            return
        _run_uploads(cfg, repo, logger, bot, ready)
    finally:
        if owns_bot and bot is not None:
            bot.close()


def _run_uploads(
    cfg: AppConfig,
    repo: Repository,
    logger: logging.Logger,
    bot: TelegramBot | None,
    ready: list[dict[str, Any]],
) -> None:
    token = get_access_token(cfg.yt_token_file, cfg.yt_client_id, cfg.yt_client_secret)
    for video in ready:
        vid = video["id"]
        st = VideoState(video["state"])
        src_path = Path(video["original_path"])
        try:
            if not video.get("thumbnail_approved") or not video.get("video_approved"):
                raise ValueError("Cannot upload without both thumbnail and video approvals")
            if not src_path.exists():
                raise FileNotFoundError(f"Video file missing before upload: {src_path}")
            if video.get("sha256") and compute_sha256(src_path) != video["sha256"]:
                raise ValueError("Video SHA-256 changed before upload; aborting")

            yt_id = video.get("youtube_video_id")
            mode = (video.get("publish_mode") or "scheduled").lower()
            if st == VideoState.APPROVED:
                repo.transition(vid, VideoState.UPLOADING)
                meta = json.loads(video["metadata_json"])
                yt_id = resumable_upload(
                    access_token=token,
                    file_path=src_path,
                    metadata=meta,
                    publish_at_iso=video.get("scheduled_at_iso"),
                    publish_mode=mode,
                    session_uri=video.get("upload_session_uri"),
                    bytes_sent=int(video.get("upload_bytes_sent") or 0),
                    on_progress=lambda uri, sent: repo.update_fields(vid, upload_session_uri=uri, upload_bytes_sent=sent),
                )
                repo.transition(vid, VideoState.SETTING_THUMBNAIL, youtube_video_id=yt_id)

            if not video.get("thumbnail_attached"):
                assert yt_id is not None
                logger.info("Waiting for YouTube processing completion before setting thumbnail for %s (%s)...", vid, yt_id)
                set_youtube_thumbnail(token, yt_id, Path(video["thumbnail_path"]))
                repo.update_fields(vid, thumbnail_attached=1)

            archived = safe_move_file(src_path, cfg.scheduled_dir)
            repo.transition(vid, VideoState.SCHEDULED, archived_path=str(archived))
            meta = json.loads(video["metadata_json"])
            logger.info("Uploaded %s (%s) as YouTube video %s", vid, mode, yt_id)
            if bot:
                if mode == "public":
                    header = "Uploaded & published (Public) on YouTube!"
                    vis_line = "Visibility: Public (Published immediately)"
                elif mode == "unlisted":
                    header = "Uploaded as Unlisted on YouTube!"
                    vis_line = "Visibility: Unlisted"
                else:
                    header = "Uploaded & scheduled on YouTube!"
                    vis_line = (
                        f"Visibility: Scheduled\n"
                        f"Scheduled: {video['scheduled_date']} {video['scheduled_time']} ({cfg.timezone})"
                    )
                bot.send_message(
                    f"{header}\n"
                    f"Title: {meta['title']}\n"
                    f"{vis_line}\n"
                    f"Video ID: {yt_id}\n"
                    f"Thumbnail: Verified\n"
                    f"YT Studio: https://studio.youtube.com/video/{yt_id}/edit"
                )
        except Exception as exc:
            logger.error("Upload/schedule failed for %s: %s", vid, exc)
            latest = repo.get_video(vid) or video
            has_yt_id = bool(latest.get("youtube_video_id"))
            target_state = VideoState.RECOVERY_REQUIRED if has_yt_id else VideoState.FAILED
            repo.transition(vid, target_state, last_error=str(exc), retry_count=int(video.get("retry_count") or 0) + 1)
            if bot:
                bot.send_message(f"Upload failed for {video['filename']} ({target_state.value}): {str(exc)[:250]}")


def poll_telegram_once(
    cfg: AppConfig,
    repo: Repository,
    logger: logging.Logger,
    timeout: int = 0,
) -> int:
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        return 0
    bot = TelegramBot(cfg.telegram_bot_token, cfg.telegram_chat_id)
    try:
        offset_file = cfg.data_dir / "tg_offset.txt"
        offset = int(offset_file.read_text().strip()) if offset_file.exists() else 0
        ext_slots: set[str] = set()
        try:
            tok = get_access_token(cfg.yt_token_file, cfg.yt_client_id, cfg.yt_client_secret)
            ext_slots = list_scheduled_slots_on_youtube(tok, cfg.timezone)
        except Exception:
            pass
        updates = bot.get_updates(offset=offset, timeout=timeout)
        for u in updates:
            offset = max(offset, int(u["update_id"]) + 1)
            handle_telegram_update(u, bot, repo, cfg, external_slots=ext_slots)
        offset_file.write_text(str(offset), encoding="utf-8")
        return len(updates)
    finally:
        bot.close()


WAITABLE_STATES: list[VideoState] = [
    VideoState.GENERATING_THUMBNAIL,
    VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
    VideoState.WAITING_FOR_VIDEO_APPROVAL,
    VideoState.WAITING_FOR_CUSTOM_SCHEDULE,
    VideoState.WAITING_FOR_VISIBILITY,
    VideoState.APPROVED,
    VideoState.UPLOADING,
    VideoState.UPLOAD_PROCESSING,
    VideoState.SETTING_THUMBNAIL,
]


@contextmanager
def acquire_poller_lock(lock_path: Path) -> Iterator[bool]:
    """Acquires an OS non-blocking lock so only one Telegram poller runs at a time."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = lock_path.open("a+", encoding="utf-8")
    locked = False
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
    except OSError:
        locked = False
    try:
        yield locked
    finally:
        if locked:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def run_engine_loop(
    cfg: AppConfig,
    repo: Repository,
    logger: logging.Logger,
    *,
    enable_scanner: bool = True,
    wait_until_idle: bool = False,
    timeout_seconds: float = 0.0,
) -> int:
    """Runs Telegram FastPoller + background upload (and optional scanner) until stopped or idle."""
    offset_file = cfg.data_dir / "tg_offset.txt"
    offset = int(offset_file.read_text().strip()) if offset_file.exists() else 0

    stop_event = threading.Event()
    upload_wake = threading.Event()
    upload_active = threading.Event()
    if repo.list_videos([VideoState.APPROVED, VideoState.SETTING_THUMBNAIL]):
        upload_active.set()
        upload_wake.set()

    ext_slots_lock = threading.Lock()
    ext_slots_cache: set[str] = set()

    def _stop(_sig: int, _frame: Any) -> None:
        stop_event.set()
        upload_wake.set()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)

    def scanner_worker() -> None:
        scan_repo = Repository(cfg.db_path)
        while not stop_event.is_set():
            try:
                scan_raw_folder(cfg, scan_repo)
                process_inspections(cfg, scan_repo, logger)
            except Exception as exc:
                logger.error("Scanner worker error: %s", exc)
            stop_event.wait(2.0)

    def youtube_worker() -> None:
        yt_repo = Repository(cfg.db_path)
        last_slot_sync = 0.0
        while not stop_event.is_set():
            try:
                now_ts = time.monotonic()
                if now_ts - last_slot_sync >= 60.0:
                    try:
                        tok = get_access_token(cfg.yt_token_file, cfg.yt_client_id, cfg.yt_client_secret)
                        slots = list_scheduled_slots_on_youtube(tok, cfg.timezone)
                        with ext_slots_lock:
                            ext_slots_cache.clear()
                            ext_slots_cache.update(slots)
                    except Exception:
                        pass
                    last_slot_sync = now_ts
                upload_active.set()
                try:
                    upload_and_schedule_ready(cfg, yt_repo, logger, bot=bot)
                finally:
                    upload_active.clear()
            except Exception as exc:
                upload_active.clear()
                logger.error("YouTube worker error: %s", exc)
            upload_wake.wait(timeout=10.0)
            upload_wake.clear()

    bridge: CSharpTelegramBridge | None = None
    poller_cmd = find_or_build_poller(cfg.root_dir, logger)
    if poller_cmd:
        try:
            bridge = CSharpTelegramBridge(
                poller_cmd,
                cfg.telegram_bot_token,
                cfg.telegram_chat_id,
                offset=offset,
                poll_timeout=25,
                logger=logger,
            )
        except Exception as exc:
            logger.warning("Failed to start C# TelegramFastPoller (using Python keep-alive fallback): %s", exc)
            bridge = None

    bot = TelegramBot(cfg.telegram_bot_token, cfg.telegram_chat_id, bridge=bridge)
    t_scan: threading.Thread | None = None
    if enable_scanner:
        t_scan = threading.Thread(target=scanner_worker, daemon=True, name="yt-scanner")
        t_scan.start()
    t_yt = threading.Thread(target=youtube_worker, daemon=True, name="yt-uploader")
    t_yt.start()

    mode_name = "C# HTTP/2 TelegramFastPoller" if (bridge and bridge.is_alive()) else "Python keep-alive poller"
    logger.info(
        "YouTube Automation Engine %s (%s, RAW=%s)...",
        "waiting for pending approvals/uploads" if wait_until_idle else "running",
        mode_name,
        cfg.raw_dir,
    )
    last_activity_ts = time.monotonic()
    timed_out = False
    try:
        while not stop_event.is_set():
            pending = repo.list_videos(WAITABLE_STATES)
            if wait_until_idle and not pending and not upload_active.is_set():
                logger.info("All pending videos finished.")
                print("ALL_PENDING_COMPLETED")
                break
            if upload_active.is_set():
                last_activity_ts = time.monotonic()
            elif timeout_seconds > 0 and (time.monotonic() - last_activity_ts) >= timeout_seconds:
                if wait_until_idle or pending:
                    timed_out = True
                    minutes = int(timeout_seconds // 60)
                    dur_label = f"{minutes} minute(s)" if timeout_seconds >= 60 else f"{int(timeout_seconds)} second(s)"
                    logger.info("Telegram inactivity timeout reached (%s) with %d pending video(s).", dur_label, len(pending))
                    try:
                        bot.send_message(
                            f"Safety stop: No Telegram reply received for {dur_label}. "
                            f"Stopping wait process — {len(pending)} pending video(s) remain saved."
                        )
                    except Exception:
                        pass
                    print(f"WAIT_TIMED_OUT: Stopped after {timeout_seconds:.0f}s of Telegram inactivity ({len(pending)} pending saved).")
                    break
            try:
                if bridge is not None and bridge.is_alive():
                    wait_slice = 0.5
                    if timeout_seconds > 0:
                        rem = max(0.05, timeout_seconds - (time.monotonic() - last_activity_ts))
                        wait_slice = min(0.5, rem)
                    updates = bridge.drain_updates(wait_seconds=wait_slice)
                else:
                    if bridge is not None:
                        logger.warning("C# TelegramFastPoller exited; switching to Python keep-alive polling.")
                        bridge.close()
                        bridge = None
                        bot.bridge = None
                    poll_t = 5 if wait_until_idle else 20
                    if timeout_seconds > 0:
                        rem = max(0.0, timeout_seconds - (time.monotonic() - last_activity_ts))
                        poll_t = min(poll_t, max(0, int(rem)))
                    updates = bot.get_updates(offset=offset, timeout=poll_t)

                if updates:
                    last_activity_ts = time.monotonic()
                for u in updates:
                    offset = max(offset, int(u["update_id"]) + 1)
                    with ext_slots_lock:
                        cur_slots = set(ext_slots_cache)
                    res = handle_telegram_update(u, bot, repo, cfg, external_slots=cur_slots)
                    if isinstance(res, str) and res.startswith("video_approved:"):
                        upload_active.set()
                        upload_wake.set()
                if updates:
                    offset_file.write_text(str(offset), encoding="utf-8")
            except Exception as exc:
                logger.error("Telegram loop error: %s", exc)
                stop_event.wait(min(1.5, timeout_seconds) if timeout_seconds > 0 else 1.5)
    finally:
        stop_event.set()
        upload_wake.set()
        if t_scan is not None:
            t_scan.join(timeout=3.0)
        t_yt.join(timeout=5.0)
        if bridge is not None:
            bridge.close()
        bot.close()
    logger.info("Engine loop stopped cleanly%s.", " (inactivity timeout)" if timed_out else "")
    return 0


def wait_for_pending_videos(
    cfg: AppConfig,
    repo: Repository,
    logger: logging.Logger,
    timeout_seconds: float | None = None,
) -> int:
    """Waits until pending approval/upload videos complete or Telegram is inactive for timeout_seconds."""
    eff_timeout = cfg.telegram_idle_timeout_seconds if timeout_seconds is None else timeout_seconds
    pending = repo.list_videos(WAITABLE_STATES)
    if not pending:
        logger.info("No pending videos awaiting approval or upload.")
        return 0

    with acquire_poller_lock(cfg.data_dir / "poller.lock") as has_lock:
        if has_lock:
            return run_engine_loop(
                cfg,
                repo,
                logger,
                enable_scanner=False,
                wait_until_idle=True,
                timeout_seconds=eff_timeout,
            )

        logger.info("Another engine instance holds the Telegram poller lock; monitoring DB until pending videos complete...")
        last_activity_ts = time.monotonic()
        prev_snap = [
            (v["id"], v["state"], v.get("thumbnail_version"), v.get("scheduled_at_iso"), v.get("publish_mode"))
            for v in pending
        ]
        while True:
            remaining = repo.list_videos(WAITABLE_STATES)
            if not remaining:
                logger.info("All pending videos completed by active engine instance.")
                print("ALL_PENDING_COMPLETED")
                return 0
            cur_snap = [
                (v["id"], v["state"], v.get("thumbnail_version"), v.get("scheduled_at_iso"), v.get("publish_mode"))
                for v in remaining
            ]
            uploading_now = any(
                v["state"] in {VideoState.UPLOADING.value, VideoState.UPLOAD_PROCESSING.value, VideoState.SETTING_THUMBNAIL.value}
                for v in remaining
            )
            if cur_snap != prev_snap or uploading_now:
                prev_snap = cur_snap
                last_activity_ts = time.monotonic()
            elif eff_timeout > 0 and (time.monotonic() - last_activity_ts) >= eff_timeout:
                logger.info("Inactivity wait timeout reached (%.0fs) with %d video(s) still pending.", eff_timeout, len(remaining))
                print(f"WAIT_TIMED_OUT: Stopped after {eff_timeout:.0f}s of Telegram inactivity ({len(remaining)} pending saved).")
                return 0
            time.sleep(min(0.5, eff_timeout) if eff_timeout > 0 else 0.5)


def main() -> int:
    parser = argparse.ArgumentParser(prog="yt-automation", description="Local YouTube Automation Engine")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan")
    p_run = sub.add_parser("run")
    p_run.add_argument("--idle-timeout", type=float, default=0.0, help="Optional inactivity stop seconds when pending approvals receive no Telegram reply (0 = unlimited)")
    sub.add_parser("status")
    sub.add_parser("failed")
    sub.add_parser("upload-approved")

    p_poll = sub.add_parser("poll-telegram")
    p_poll.add_argument("--wait", action="store_true", help="Stay active until pending approvals/uploads finish or Telegram is inactive")
    p_poll.add_argument("--timeout", type=float, default=None, help="Inactivity stop seconds when --wait is set (defaults to TELEGRAM_IDLE_TIMEOUT_SECONDS, 1800s / 30 min; 0 = unlimited)")

    p_wait = sub.add_parser("wait-pending")
    p_wait.add_argument("--timeout", type=float, default=None, help="Inactivity stop seconds (defaults to TELEGRAM_IDLE_TIMEOUT_SECONDS, 1800s / 30 min; 0 = unlimited)")

    p_meta = sub.add_parser("submit-metadata")
    p_meta.add_argument("video_id")
    p_meta.add_argument("--json", dest="json_str")
    p_meta.add_argument("--json-file")
    p_meta.add_argument("--thumbnail-path")
    p_meta.add_argument("--no-text-overlay", action="store_true")
    p_meta.add_argument("--no-telegram", action="store_true")

    p_retry = sub.add_parser("retry")
    p_retry.add_argument("video_id")

    p_cancel = sub.add_parser("cancel")
    p_cancel.add_argument("video_id")

    args = parser.parse_args()
    cfg = load_config()
    cfg.ensure_dirs()
    logger = setup_logging(cfg.logs_dir)
    repo = Repository(cfg.db_path)

    if args.cmd in {"scan", "upload-approved", "run"}:
        recovered = run_startup_recovery(repo)
        if recovered:
            logger.info("Recovered interrupted videos: %s", recovered)

    if args.cmd == "status":
        all_v = repo.list_videos()
        print(f"DB: {cfg.db_path} ({len(all_v)} total)")
        for v in all_v:
            print(f"  {v['id']} | {v['state']} | {v['filename']} | yt={v.get('youtube_video_id') or '-'}")
        return 0

    if args.cmd == "failed":
        bad = repo.list_videos([VideoState.FAILED, VideoState.RECOVERY_REQUIRED])
        if not bad:
            print("No failed or recovery-required videos.")
        for v in bad:
            print(f"{v['id']} | {v['state']} | {v['filename']} | error={v.get('last_error')}")
        return 0

    if args.cmd == "retry":
        v = repo.get_video(args.video_id)
        if not v:
            print(f"Video not found: {args.video_id}")
            return 1
        target = VideoState.SETTING_THUMBNAIL if v.get("youtube_video_id") else VideoState.DISCOVERED
        repo.transition(args.video_id, target, last_error=None)
        print(f"Reset {args.video_id} to {target.value}")
        return 0

    if args.cmd == "cancel":
        v = repo.get_video(args.video_id)
        if not v:
            print(f"Video not found: {args.video_id}")
            return 1
        repo.transition(args.video_id, VideoState.FAILED, last_error="Cancelled by operator")
        print(f"Cancelled {args.video_id}")
        return 0

    if args.cmd == "scan":
        scan_raw_folder(cfg, repo)
        ready = process_inspections(cfg, repo, logger)
        waiting_meta = repo.list_videos([VideoState.GENERATING_METADATA])
        for v in waiting_meta:
            insp = json.loads(v["inspection_json"])
            tsize = insp.get("thumbnail_size") or ([720, 1280] if v["video_type"] == "short" else [1280, 720])
            aspect = insp.get("aspect_label") or ("9:16" if v["video_type"] == "short" else "16:9")
            print(
                f"NEEDS_METADATA {v['id']} | {v['filename']} | {v['video_type']} "
                f"| thumb={tsize[0]}x{tsize[1]} ({aspect}) | filmstrip={insp.get('filmstrip_path')}"
            )
        if not waiting_meta and not ready:
            active_reviews = repo.list_videos(ACTIVE_REVIEW_STATES)
            if active_reviews:
                cur = active_reviews[0]
                print(
                    f"ACTIVE_REVIEW {cur['id']} | {cur['filename']} | {cur['state']} "
                    f"(waiting for Telegram approval/denial before queuing next video)"
                )
            else:
                print("No videos awaiting metadata.")
        return 0

    if args.cmd == "submit-metadata":
        raw_text = Path(args.json_file).read_text(encoding="utf-8") if args.json_file else args.json_str
        if not raw_text:
            print("Provide --json or --json-file", file=sys.stderr)
            return 1
        try:
            payload = json.loads(raw_text)
            if args.thumbnail_path:
                payload["custom_thumbnail_path"] = args.thumbnail_path
            if args.no_text_overlay:
                payload["thumbnail_overlay_text"] = False
            updated = submit_metadata_for_video(cfg, repo, args.video_id, payload, send_telegram=not args.no_telegram)
            print(f"Submitted metadata & thumbnail for {updated['id']} -> {updated['state']}")
            return 0
        except MetadataValidationError as exc:
            print(f"Metadata validation error: {exc}", file=sys.stderr)
            return 1

    if args.cmd == "upload-approved":
        upload_and_schedule_ready(cfg, repo, logger)
        return 0

    if args.cmd == "poll-telegram":
        if args.wait:
            errs = cfg.validate(require_external=True)
            if errs:
                logger.error("Config validation failed: %s", "; ".join(errs))
                return 1
            return wait_for_pending_videos(cfg, repo, logger, timeout_seconds=args.timeout)
        with acquire_poller_lock(cfg.data_dir / "poller.lock") as has_lock:
            if not has_lock:
                logger.info("Telegram poller lock held by active engine; skipping duplicate poll.")
                return 0
            try:
                count = poll_telegram_once(cfg, repo, logger, timeout=0)
                logger.info("Processed %d Telegram update(s).", count)
            except Exception as exc:
                logger.warning("Telegram poll skipped/failed: %s", exc)
        return 0

    if args.cmd == "wait-pending":
        errs = cfg.validate(require_external=True)
        if errs:
            logger.error("Config validation failed: %s", "; ".join(errs))
            return 1
        return wait_for_pending_videos(cfg, repo, logger, timeout_seconds=args.timeout)

    if args.cmd == "run":
        errs = cfg.validate(require_external=True)
        if errs:
            logger.error("Config validation failed: %s", "; ".join(errs))
            return 1
        with acquire_poller_lock(cfg.data_dir / "poller.lock") as has_lock:
            if not has_lock:
                logger.error("Another app.main run instance is already polling Telegram.")
                return 1
            return run_engine_loop(
                cfg,
                repo,
                logger,
                enable_scanner=True,
                wait_until_idle=False,
                timeout_seconds=args.idle_timeout,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
