from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.ai.thumbnail import generate_thumbnail
from app.config import AppConfig
from app.database.models import VideoState
from app.database.repository import Repository
from app.scheduling.scheduler import (
    InvalidScheduleError,
    ScheduleConflictError,
    next_available_slot,
    parse_custom_schedule,
    reserve_or_raise,
)
from app.storage.file_manager import safe_move_file
from app.telegram.bot import TelegramBot
from app.telegram.callbacks import parse_callback_data


def send_thumbnail_step(bot: TelegramBot, repo: Repository, video: dict[str, Any]) -> None:
    vid = video["id"]
    ver = int(video.get("thumbnail_version") or 1)
    meta = json.loads(video["metadata_json"])
    probe = json.loads(video["probe_json"])
    caption = (
        f"Step 1/2 — Thumbnail Approval (v{ver})\n\n"
        f"File: {video['filename']}\n"
        f"Duration: {float(probe['duration']):.1f}s ({video['video_type']})\n\n"
        f"Summary: {meta.get('summary', '')[:220]}"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "APPROVE THUMBNAIL", "callback_data": f"thumb_approve:{vid}:v{ver}"},
                {"text": "REGENERATE", "callback_data": f"thumb_regen:{vid}:v{ver}"},
            ],
            [{"text": "DENY", "callback_data": f"deny:{vid}:v{ver}"}],
        ]
    }
    msg = bot.send_photo(Path(video["thumbnail_path"]), caption, reply_markup=markup)
    repo.update_fields(vid, telegram_thumb_msg_id=msg.get("message_id"))


def send_video_step(bot: TelegramBot, repo: Repository, video: dict[str, Any]) -> None:
    vid = video["id"]
    meta = json.loads(video["metadata_json"])
    text = (
        f"Step 2/2 — Video Approval\n\n"
        f"Title: {meta['title']}\n"
        f"Type: {video['video_type']} | Category: {meta['category_id']} | Lang: {meta['language']}\n"
        f"AI Disclosure: {'Yes' if meta.get('ai_disclosure') else 'No'}\n"
        f"Scheduled ({video.get('scheduled_date')} {video.get('scheduled_time')} Asia/Kolkata)\n\n"
        f"Tags: {', '.join(meta['tags'])}\n\n"
        f"Description:\n{meta['description'][:1500]}"
    )
    markup = {
        "inline_keyboard": [
            [
                {"text": "APPROVE VIDEO", "callback_data": f"video_approve:{vid}"},
                {"text": "DENY", "callback_data": f"deny:{vid}"},
            ],
            [{"text": "SCHEDULE FOR OTHER DATE", "callback_data": f"reschedule:{vid}"}],
        ]
    }
    msg = bot.send_message(text, reply_markup=markup)
    repo.update_fields(vid, telegram_video_msg_id=msg.get("message_id"))


def handle_telegram_update(
    update: dict[str, Any],
    bot: TelegramBot,
    repo: Repository,
    cfg: AppConfig,
    external_slots: set[str] | None = None,
) -> str | None:
    cb = update.get("callback_query")
    if cb:
        cb_id = str(cb["id"])
        chat_id = (cb.get("message") or {}).get("chat", {}).get("id")
        if not bot.is_authorized(chat_id):
            return "unauthorized"
        if not repo.mark_callback_processed(cb_id):
            bot.answer_callback(cb_id, "Already processed")
            return "duplicate"

        parsed = parse_callback_data(cb.get("data", ""))
        if not parsed:
            bot.answer_callback(cb_id, "Invalid action")
            return None

        video = repo.get_video(parsed.video_id)
        if not video:
            bot.answer_callback(cb_id, "Video not found")
            return None

        st = VideoState(video["state"])
        if parsed.action == "thumb_approve":
            if st != VideoState.WAITING_FOR_THUMBNAIL_APPROVAL or (
                parsed.version is not None and parsed.version != int(video["thumbnail_version"])
            ):
                bot.answer_callback(cb_id, "Stale thumbnail button")
                return "stale"
            bot.answer_callback(cb_id, "Thumbnail approved!")
            repo.record_approval(video["id"], "thumbnail", "approve", str(chat_id), cb.get("data"))
            d_str, t_str, dt = next_available_slot(repo, cfg.post_time, cfg.timezone, external_slots)
            iso = reserve_or_raise(repo, video["id"], d_str, t_str, dt, external_slots)
            updated = repo.transition(
                video["id"],
                VideoState.WAITING_FOR_VIDEO_APPROVAL,
                thumbnail_approved=1,
                scheduled_date=d_str,
                scheduled_time=t_str,
                scheduled_at_iso=iso,
            )
            send_video_step(bot, repo, updated)
            return f"thumb_approved:{video['id']}"

        if parsed.action == "thumb_regen":
            if st != VideoState.WAITING_FOR_THUMBNAIL_APPROVAL or (
                parsed.version is not None and parsed.version != int(video["thumbnail_version"])
            ):
                bot.answer_callback(cb_id, "Stale thumbnail button")
                return "stale"
            bot.answer_callback(cb_id, "Regenerating thumbnail...")
            if video.get("telegram_thumb_msg_id"):
                bot.clear_buttons(int(video["telegram_thumb_msg_id"]))
            repo.transition(video["id"], VideoState.GENERATING_THUMBNAIL)
            new_ver = int(video["thumbnail_version"]) + 1
            insp = json.loads(video["inspection_json"])
            meta = json.loads(video["metadata_json"])
            frames = insp.get("candidate_frames") or []
            # Rotate frame choice on regeneration
            rotated = frames[new_ver % len(frames) :] + frames[: new_ver % len(frames)] if frames else []
            t_path = generate_thumbnail(video["id"], new_ver, rotated, meta["thumbnail_headline"], cfg.thumb_dir)
            updated = repo.transition(
                video["id"],
                VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
                thumbnail_path=str(t_path),
                thumbnail_version=new_ver,
            )
            send_thumbnail_step(bot, repo, updated)
            return f"thumb_regen:{video['id']}"

        if parsed.action == "video_approve":
            if st != VideoState.WAITING_FOR_VIDEO_APPROVAL:
                bot.answer_callback(cb_id, "Video is not awaiting approval")
                return "stale"
            src = Path(video["original_path"])
            try:
                if src.exists() and src.parent.resolve() != cfg.accepted_dir.resolve():
                    accepted_path = safe_move_file(src, cfg.accepted_dir)
                else:
                    accepted_path = src
            except OSError as exc:
                bot.answer_callback(cb_id, "Move to Accepted folder failed")
                bot.send_message(f"Could not move {video['filename']} to Accepted folder: {exc}")
                return f"error:{video['id']}"
            bot.answer_callback(cb_id, "Approved! Moved to Accepted folder & queued for upload...")
            repo.record_approval(video["id"], "video", "approve", str(chat_id), cb.get("data"))
            repo.transition(
                video["id"],
                VideoState.APPROVED,
                video_approved=1,
                original_path=str(accepted_path),
            )
            return f"video_approved:{video['id']}"

        if parsed.action == "reschedule":
            if st != VideoState.WAITING_FOR_VIDEO_APPROVAL:
                bot.answer_callback(cb_id, "Not awaiting schedule")
                return "stale"
            bot.answer_callback(cb_id, "Reply with YYYY-MM-DD [HH:MM]")
            repo.transition(video["id"], VideoState.WAITING_FOR_CUSTOM_SCHEDULE)
            bot.send_message(
                f"Send the custom schedule date (and optional time) for {video['filename']}:\n"
                f"Examples:\n- 2026-12-20 (defaults to 9:00 PM Asia/Kolkata)\n- 2026-12-20 18:30"
            )
            return f"reschedule:{video['id']}"

        if parsed.action == "deny":
            if st not in {
                VideoState.WAITING_FOR_THUMBNAIL_APPROVAL,
                VideoState.WAITING_FOR_VIDEO_APPROVAL,
                VideoState.WAITING_FOR_CUSTOM_SCHEDULE,
            }:
                bot.answer_callback(cb_id, "Already finalized")
                return "stale"
            bot.answer_callback(cb_id, "Denied")
            repo.record_approval(video["id"], st.value, "deny", str(chat_id), cb.get("data"))
            src = Path(video["original_path"])
            dst = safe_move_file(src, cfg.denied_dir) if src.exists() else None
            repo.transition(
                video["id"],
                VideoState.DENIED,
                archived_path=str(dst) if dst else None,
            )
            bot.send_message(f"Denied {video['filename']}. Moved to Denied folder.")
            return f"denied:{video['id']}"

    msg = update.get("message")
    if msg and msg.get("text"):
        chat_id = (msg.get("chat") or {}).get("id")
        if not bot.is_authorized(chat_id):
            return "unauthorized"
        waiting = repo.list_videos([VideoState.WAITING_FOR_CUSTOM_SCHEDULE])
        if not waiting:
            return None
        target = waiting[0]
        try:
            d_str, t_str, dt = parse_custom_schedule(msg["text"], cfg.post_time, cfg.timezone)
            iso = reserve_or_raise(repo, target["id"], d_str, t_str, dt, external_slots)
            updated = repo.transition(
                target["id"],
                VideoState.WAITING_FOR_VIDEO_APPROVAL,
                scheduled_date=d_str,
                scheduled_time=t_str,
                scheduled_at_iso=iso,
                schedule_manual=1,
            )
            send_video_step(bot, repo, updated)
            return f"custom_schedule:{target['id']}"
        except (InvalidScheduleError, ScheduleConflictError) as exc:
            bot.send_message(f"Invalid schedule: {exc}\nPlease reply with a future YYYY-MM-DD [HH:MM] slot.")
            return "invalid_schedule"
    return None
