from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.config import load_config
from app.database.models import VideoState
from app.database.repository import Repository
from app.main import process_inspections, setup_logging, submit_metadata_for_video
from app.recovery.recovery_manager import run_startup_recovery
from app.scanner.watcher import scan_raw_folder
from app.storage.file_manager import safe_move_file
from app.telegram.approvals import handle_telegram_update
from app.telegram.bot import TelegramBot


def make_test_video(path: Path, freq: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=3:size=720x1280:rate=24",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def test_end_to_end_pipeline_with_mocked_telegram_and_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW Videos"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted Videos"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Raw Thumnails"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)
    logger = setup_logging(cfg.logs_dir)

    raw_vid = cfg.raw_dir / "demo_short.mp4"
    make_test_video(raw_vid)

    # 1. Scan & Inspect (with missing VIDEO_USE_DIR -> FFmpeg fallback, no ElevenLabs)
    assert cfg.video_use_dir == (tmp_path / "video-use").resolve()
    discovered = scan_raw_folder(cfg, repo, stability_seconds=0.1)
    assert len(discovered) == 1
    ready = process_inspections(cfg, repo, logger)
    assert len(ready) == 1
    vid = ready[0]["id"]
    assert ready[0]["video_type"] == "short"
    import json as _json
    insp = _json.loads(ready[0]["inspection_json"])
    assert insp["used_video_use"] is False
    assert insp["transcription_status"] == "not_implemented"
    assert Path(insp["filmstrip_path"]).exists()
    assert len(insp["candidate_frames"]) == 6

    # 2. Submit Metadata & Auto-Generate Thumbnail (without Telegram network)
    updated = submit_metadata_for_video(
        cfg,
        repo,
        vid,
        {
            "title": "Demo Physics Short",
            "description": "A complete description of the demo physics short video with call to action.",
            "tags": ["physics", "shorts", "demo"],
            "category_id": "27",
            "language": "en",
            "thumbnail_headline": "PHYSICS TEST",
        },
        send_telegram=False,
    )
    assert updated["state"] == VideoState.WAITING_FOR_THUMBNAIL_APPROVAL.value
    assert Path(updated["thumbnail_path"]).exists()

    # 3. Mock Telegram Bot for Step 1 (Regen -> Approve) & Step 2 (Approve)
    bot = TelegramBot("fake-token", "12345")
    bot.send_photo = MagicMock(return_value={"message_id": 101})
    bot.send_message = MagicMock(return_value={"message_id": 102})
    bot.answer_callback = MagicMock()
    bot.clear_buttons = MagicMock()

    # Unauthorized user blocked
    assert handle_telegram_update({"callback_query": {"id": "c0", "data": f"thumb_approve:{vid}:v1", "message": {"chat": {"id": "999"}}}}, bot, repo, cfg) == "unauthorized"

    # Regenerate thumbnail v1 -> v2
    assert handle_telegram_update({"callback_query": {"id": "c1", "data": f"thumb_regen:{vid}:v1", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == f"thumb_regen:{vid}"
    # Stale v1 button rejected
    assert handle_telegram_update({"callback_query": {"id": "c2", "data": f"thumb_approve:{vid}:v1", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == "stale"
    # Valid v2 button approved -> moves to Step 2
    assert handle_telegram_update({"callback_query": {"id": "c3", "data": f"thumb_approve:{vid}:v2", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == f"thumb_approved:{vid}"
    # Duplicate callback rejected
    assert handle_telegram_update({"callback_query": {"id": "c3", "data": f"thumb_approve:{vid}:v2", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == "duplicate"

    # Step 2: Approve Video -> WAITING_FOR_VISIBILITY popup -> Select Scheduled -> APPROVED (moves file from RAW_DIR to ACCEPTED_DIR)
    assert handle_telegram_update({"callback_query": {"id": "c4", "data": f"video_approve:{vid}", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == f"awaiting_visibility:{vid}"
    assert repo.get_video(vid)["state"] == VideoState.WAITING_FOR_VISIBILITY.value
    assert handle_telegram_update({"callback_query": {"id": "c5", "data": f"publish_mode:{vid}:scheduled", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg) == f"video_approved:{vid}:scheduled"
    approved_rec = repo.get_video(vid)
    assert approved_rec["state"] == VideoState.APPROVED.value
    assert approved_rec["publish_mode"] == "scheduled"
    accepted_vid = Path(approved_rec["original_path"])
    assert accepted_vid.parent == cfg.accepted_dir
    assert accepted_vid.exists() and not raw_vid.exists()

    # 4. Safe Archive & Crash Recovery Simulation (ACCEPTED_DIR -> SCHEDULED_DIR)
    archived = safe_move_file(accepted_vid, cfg.scheduled_dir)
    assert archived.parent == cfg.scheduled_dir
    assert archived.exists() and not accepted_vid.exists()


def test_startup_recovery_handles_interrupted_upload_with_video_id(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "rec.db")
    repo.create_video("v1", "a.mp4", "a.mp4", 10, 1, "h1")
    repo.transition("v1", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("v1", VideoState.INSPECTING)
    repo.transition("v1", VideoState.GENERATING_METADATA)
    repo.transition("v1", VideoState.GENERATING_THUMBNAIL)
    repo.transition("v1", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL)
    repo.transition("v1", VideoState.WAITING_FOR_VIDEO_APPROVAL)
    repo.transition("v1", VideoState.APPROVED)
    repo.transition("v1", VideoState.UPLOADING, youtube_video_id="yt999", thumbnail_attached=0)

    recovered = run_startup_recovery(repo)
    assert "v1" in recovered
    # Preserves youtube_video_id and goes straight to SETTING_THUMBNAIL without re-uploading!
    assert repo.get_video("v1")["state"] == VideoState.SETTING_THUMBNAIL.value


def test_deny_moves_video_to_denied_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW Videos"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Raw Thumbnails"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied Videos"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted Videos"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)

    raw_vid = cfg.raw_dir / "reject_me.mp4"
    raw_vid.write_bytes(b"dummy")
    repo.create_video("v_deny", str(raw_vid), raw_vid.name, 5, 1, "h_deny")
    repo.transition("v_deny", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("v_deny", VideoState.INSPECTING)
    repo.transition("v_deny", VideoState.GENERATING_METADATA)
    repo.transition("v_deny", VideoState.GENERATING_THUMBNAIL)
    repo.transition("v_deny", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL)

    bot = TelegramBot("fake-token", "12345")
    bot.answer_callback = MagicMock()
    bot.send_message = MagicMock()

    res = handle_telegram_update(
        {"callback_query": {"id": "c_deny", "data": "deny:v_deny", "message": {"chat": {"id": "12345"}}}},
        bot,
        repo,
        cfg,
    )
    assert res == "denied:v_deny"
    rec = repo.get_video("v_deny")
    assert rec["state"] == VideoState.DENIED.value
    assert not raw_vid.exists()
    assert Path(rec["archived_path"]).parent == cfg.denied_dir
    assert Path(rec["archived_path"]).exists()


def test_custom_date_opens_visibility_popup_and_supports_public_and_unlisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW Videos"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Raw Thumbnails"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)

    for idx, mode in enumerate(("unlisted", "public"), start=1):
        vid = f"v_{mode}"
        raw_vid = cfg.raw_dir / f"{mode}.mp4"
        raw_vid.write_bytes(b"dummy-video")
        repo.create_video(vid, str(raw_vid), raw_vid.name, 11, 1, f"h_{mode}")
        repo.transition(vid, VideoState.WAITING_FOR_FILE_STABILITY)
        repo.transition(vid, VideoState.INSPECTING)
        repo.transition(vid, VideoState.GENERATING_METADATA)
        repo.transition(
            vid,
            VideoState.GENERATING_THUMBNAIL,
            metadata_json={"title": f"Title {mode}", "description": "Desc", "tags": ["a"], "category_id": "22", "language": "en"},
        )
        repo.transition(vid, VideoState.WAITING_FOR_THUMBNAIL_APPROVAL, thumbnail_version=1)

        bot = TelegramBot("fake-token", "12345")
        bot.answer_callback = MagicMock()
        bot.clear_buttons = MagicMock()
        bot.send_message = MagicMock(return_value={"message_id": 200 + idx})

        # Approve thumbnail -> Step 2
        assert handle_telegram_update(
            {"callback_query": {"id": f"ta_{idx}", "data": f"thumb_approve:{vid}:v1", "message": {"chat": {"id": "12345"}}}},
            bot,
            repo,
            cfg,
        ) == f"thumb_approved:{vid}"
        assert len(repo.get_reserved_slots()) == 1

        # Click SCHEDULE FOR OTHER DATE -> reply with date -> popup opens immediately!
        assert handle_telegram_update(
            {"callback_query": {"id": f"rs_{idx}", "data": f"reschedule:{vid}", "message": {"chat": {"id": "12345"}}}},
            bot,
            repo,
            cfg,
        ) == f"reschedule:{vid}"
        assert handle_telegram_update(
            {"message": {"chat": {"id": "12345"}, "text": f"2099-12-2{idx} 18:30"}},
            bot,
            repo,
            cfg,
        ) == f"custom_schedule:{vid}"

        assert repo.get_video(vid)["state"] == VideoState.WAITING_FOR_VISIBILITY.value
        last_call = bot.send_message.call_args
        markup_str = str(last_call.kwargs.get("reply_markup", ""))
        assert f"publish_mode:{vid}:public" in markup_str
        assert f"publish_mode:{vid}:scheduled" in markup_str
        assert f"publish_mode:{vid}:unlisted" in markup_str

        # Choose Unlisted / Public -> frees schedule slot, moves file to ACCEPTED_DIR, stores publish_mode
        assert handle_telegram_update(
            {"callback_query": {"id": f"pm_{idx}", "data": f"publish_mode:{vid}:{mode}", "message": {"chat": {"id": "12345"}}}},
            bot,
            repo,
            cfg,
        ) == f"video_approved:{vid}:{mode}"

        rec = repo.get_video(vid)
        assert rec["state"] == VideoState.APPROVED.value
        assert rec["publish_mode"] == mode
        assert repo.get_reserved_slots() == set()
        moved = Path(rec["original_path"])
        assert moved.parent == cfg.accepted_dir
        assert moved.exists() and not raw_vid.exists()


def test_startup_recovery_preserves_generating_metadata_and_rescans_discovered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW Videos"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Raw Thumbnails"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)

    # 1. Video waiting in GENERATING_METADATA must NOT be reset by startup recovery
    vid_meta = cfg.raw_dir / "awaiting_meta.mp4"
    make_test_video(vid_meta)
    repo.create_video("v_meta", str(vid_meta), vid_meta.name, vid_meta.stat().st_size, 1, "h_meta")
    repo.transition("v_meta", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("v_meta", VideoState.INSPECTING)
    repo.transition("v_meta", VideoState.GENERATING_METADATA)

    rec_meta = run_startup_recovery(repo)
    assert "v_meta" not in rec_meta
    assert repo.get_video("v_meta")["state"] == VideoState.GENERATING_METADATA.value

    # 2. Once v_meta moves past review (APPROVED), interrupted mid-INSPECTING recovers to DISCOVERED and rescans
    repo.transition("v_meta", VideoState.GENERATING_THUMBNAIL)
    repo.transition("v_meta", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL)
    repo.transition("v_meta", VideoState.WAITING_FOR_VIDEO_APPROVAL)
    repo.transition("v_meta", VideoState.APPROVED, video_approved=1)

    vid_insp = cfg.raw_dir / "interrupted_inspect.mp4"
    make_test_video(vid_insp, freq=660)
    repo.create_video("v_insp", str(vid_insp), vid_insp.name, vid_insp.stat().st_size, 1, "h_insp")
    repo.transition("v_insp", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("v_insp", VideoState.INSPECTING)

    recovered = run_startup_recovery(repo)
    assert "v_insp" in recovered
    assert repo.get_video("v_insp")["state"] == VideoState.DISCOVERED.value

    rescanned = scan_raw_folder(cfg, repo, stability_seconds=0.05)
    assert any(r["id"] == "v_insp" and r["state"] == VideoState.INSPECTING.value for r in rescanned)


def test_csharp_fast_bridge_protocol_and_pre_answered_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    import sys
    from app.telegram.fast_bridge import CSharpTelegramBridge, find_or_build_poller

    # 1. Verify compiled Release C# TelegramFastPoller exists (when dotnet is available)
    repo_root = Path(__file__).resolve().parent.parent
    if shutil.which("dotnet"):
        poller_cmd = find_or_build_poller(repo_root)
        assert poller_cmd is not None and Path(poller_cmd[-1]).exists()

    # 2. Test CSharpTelegramBridge JSON-line protocol with a lightweight echo bridge process
    stub = tmp_path / "fake_bridge.py"
    stub.write_text(
        "import json, sys\n"
        "print(json.dumps({'type':'ready','bot':'fast_test'}), flush=True)\n"
        "print(json.dumps({'type':'update','update':{'update_id':9,'_pre_answered':True,'callback_query':{'id':'c99','data':'thumb_approve:v_fast:v1','message':{'chat':{'id':'12345'}}}}}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'quit': break\n"
        "    print(json.dumps({'type':'rpc','id':msg['id'],'ok':True,'result':{'message_id':555}}), flush=True)\n",
        encoding="utf-8",
    )
    bridge = CSharpTelegramBridge([sys.executable, str(stub)], "tok", "12345")
    try:
        assert bridge.ready_info.get("bot") == "fast_test"
        updates = bridge.drain_updates(wait_seconds=2.0)
        assert len(updates) == 1 and updates[0]["_pre_answered"] is True

        # Handle _pre_answered update: skips duplicate answer_callback, routes send_message via bridge
        monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW"))
        monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Thumbs"))
        monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Sched"))
        monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
        monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))
        cfg = load_config(tmp_path)
        cfg.ensure_dirs()
        repo = Repository(cfg.db_path)
        repo.create_video("v_fast", str(cfg.raw_dir / "f.mp4"), "f.mp4", 10, 1, "hf")
        repo.transition("v_fast", VideoState.WAITING_FOR_FILE_STABILITY)
        repo.transition("v_fast", VideoState.INSPECTING)
        repo.transition("v_fast", VideoState.GENERATING_METADATA)
        repo.transition(
            "v_fast",
            VideoState.GENERATING_THUMBNAIL,
            metadata_json={"title": "Fast Video", "description": "Desc", "tags": ["t"], "category_id": "22", "language": "en"},
        )
        repo.transition("v_fast", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL, thumbnail_version=1)

        bot = TelegramBot("tok", "12345", bridge=bridge)
        bot.answer_callback = MagicMock()
        res = handle_telegram_update(updates[0], bot, repo, cfg)
        assert res == "thumb_approved:v_fast"
        bot.answer_callback.assert_not_called()
        assert repo.get_video("v_fast")["state"] == VideoState.WAITING_FOR_VIDEO_APPROVAL.value
    finally:
        bridge.close()


def test_wait_for_pending_videos_completes_full_approval_and_upload_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import app.main as app_main

    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Thumbs"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("YT_CLIENT_ID", "cid")
    monkeypatch.setenv("YT_CLIENT_SECRET", "csec")

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)
    logger = setup_logging(cfg.logs_dir)

    # 0 pending videos returns immediately
    assert app_main.wait_for_pending_videos(cfg, repo, logger, timeout_seconds=5.0) == 0

    # Poller lock prevents duplicate poller
    lock_file = cfg.data_dir / "poller.lock"
    with app_main.acquire_poller_lock(lock_file) as got1:
        assert got1 is True
        with app_main.acquire_poller_lock(lock_file) as got2:
            assert got2 is False

    # Seed video at WAITING_FOR_THUMBNAIL_APPROVAL + dummy thumbnail
    from app.scanner.validator import compute_sha256

    raw_vid = cfg.raw_dir / "wait_demo.mp4"
    raw_vid.write_bytes(b"video-bytes")
    thumb = cfg.thumb_dir / "v_wait_v1.jpg"
    thumb.write_bytes(b"thumb-bytes")
    repo.create_video("v_wait", str(raw_vid), raw_vid.name, raw_vid.stat().st_size, 1, compute_sha256(raw_vid))
    repo.transition("v_wait", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("v_wait", VideoState.INSPECTING)
    repo.transition("v_wait", VideoState.GENERATING_METADATA)
    repo.transition(
        "v_wait",
        VideoState.GENERATING_THUMBNAIL,
        metadata_json={"title": "Wait Loop Video", "description": "Desc", "tags": ["t"], "category_id": "22", "language": "en"},
    )
    repo.transition("v_wait", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL, thumbnail_path=str(thumb), thumbnail_version=1)

    # Stub C# bridge streams all 3 clicks in sequence while serving RPCs concurrently
    stub = tmp_path / "wait_bridge.py"
    stub.write_text(
        "import json, sys, threading, time\n"
        "print(json.dumps({'type':'ready','bot':'wait_test'}), flush=True)\n"
        "def emit_clicks():\n"
        "    for uid, data in [(1, 'thumb_approve:v_wait:v1'), (2, 'video_approve:v_wait'), (3, 'publish_mode:v_wait:public')]:\n"
        "        time.sleep(0.1)\n"
        "        print(json.dumps({'type':'update','update':{'update_id':uid,'_pre_answered':True,'callback_query':{'id':f'cb{uid}','data':data,'message':{'chat':{'id':'12345'}}}}}), flush=True)\n"
        "threading.Thread(target=emit_clicks, daemon=True).start()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'quit': break\n"
        "    print(json.dumps({'type':'rpc','id':msg['id'],'ok':True,'result':{'message_id':88}}), flush=True)\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(app_main, "find_or_build_poller", lambda _root, _log=None: [sys.executable, str(stub)])
    monkeypatch.setattr(app_main, "get_access_token", lambda *a, **kw: "fake-acc")
    monkeypatch.setattr(app_main, "list_scheduled_slots_on_youtube", lambda *a, **kw: set())
    monkeypatch.setattr(app_main, "resumable_upload", lambda *a, **kw: "yt_wait_99")
    monkeypatch.setattr(app_main, "set_youtube_thumbnail", lambda *a, **kw: None)

    rc = app_main.wait_for_pending_videos(cfg, repo, logger, timeout_seconds=15.0)
    assert rc == 0
    rec = repo.get_video("v_wait")
    assert rec["state"] == VideoState.SCHEDULED.value
    assert rec["youtube_video_id"] == "yt_wait_99"
    assert rec["publish_mode"] == "public"
    assert not raw_vid.exists()
    assert Path(rec["archived_path"]).parent == cfg.scheduled_dir
    assert Path(rec["archived_path"]).exists()


def test_sequential_queue_processes_one_video_until_approved_and_clears_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Thumbs"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)
    logger = setup_logging(cfg.logs_dir)

    v1 = cfg.raw_dir / "01_first.mp4"
    v2 = cfg.raw_dir / "02_second.mp4"
    make_test_video(v1, freq=440)
    make_test_video(v2, freq=880)

    # First scan only picks up 1 video (v1), holding v2 back
    d1 = scan_raw_folder(cfg, repo, stability_seconds=0.05)
    assert len(d1) == 1 and d1[0]["filename"] == "01_first.mp4"
    ready1 = process_inspections(cfg, repo, logger)
    assert len(ready1) == 1
    assert repo.get_by_path(str(v2)) is None

    # Subsequent scan while v1 is active does NOT start v2
    assert scan_raw_folder(cfg, repo, stability_seconds=0.05) == []

    # Approve v1 cleanly through Step 1 -> Step 2 -> Step 2b (APPROVED + moved to ACCEPTED_DIR)
    bot = TelegramBot("tok", "12345")
    bot.send_photo = MagicMock(return_value={"message_id": 1})
    bot.send_message = MagicMock(return_value={"message_id": 2})
    bot.answer_callback = MagicMock()
    bot.clear_buttons = MagicMock()
    submit_metadata_for_video(
        cfg,
        repo,
        d1[0]["id"],
        {"title": "First Short", "description": "Valid description with enough details here.", "tags": ["test"], "category_id": "22", "language": "en"},
        send_telegram=False,
    )
    handle_telegram_update({"callback_query": {"id": "q1", "data": f"thumb_approve:{d1[0]['id']}:v1", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg)
    handle_telegram_update({"callback_query": {"id": "q2", "data": f"video_approve:{d1[0]['id']}", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg)
    handle_telegram_update({"callback_query": {"id": "q3", "data": f"publish_mode:{d1[0]['id']}:public", "message": {"chat": {"id": "12345"}}}}, bot, repo, cfg)
    assert repo.get_video(d1[0]["id"])["state"] == VideoState.APPROVED.value

    # Now v2 automatically starts on the next scan!
    d2 = scan_raw_folder(cfg, repo, stability_seconds=0.05)
    assert len(d2) == 1 and d2[0]["filename"] == "02_second.mp4"

    # Orphaned active review (missing file) clears automatically instead of blocking queue
    v2.unlink()
    v3 = cfg.raw_dir / "03_third.mp4"
    make_test_video(v3, freq=1320)
    d3 = scan_raw_folder(cfg, repo, stability_seconds=0.05)
    assert repo.get_video(d2[0]["id"])["state"] == VideoState.FAILED.value
    assert len(d3) == 1 and d3[0]["filename"] == "03_third.mp4"


def _seed_inactivity_test_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, video_id: str
) -> tuple[object, Repository, object]:
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Thumbs"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Scheduled"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setenv("YT_CLIENT_ID", "cid")
    monkeypatch.setenv("YT_CLIENT_SECRET", "csec")

    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)
    logger = setup_logging(cfg.logs_dir)

    from app.scanner.validator import compute_sha256

    raw_vid = cfg.raw_dir / f"{video_id}.mp4"
    raw_vid.write_bytes(b"video-bytes-" + video_id.encode("ascii"))
    thumb = cfg.thumb_dir / f"{video_id}_v1.jpg"
    thumb.write_bytes(b"thumb-bytes")
    repo.create_video(video_id, str(raw_vid), raw_vid.name, raw_vid.stat().st_size, 1, compute_sha256(raw_vid))
    repo.transition(video_id, VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition(video_id, VideoState.INSPECTING)
    repo.transition(video_id, VideoState.GENERATING_METADATA)
    repo.transition(
        video_id,
        VideoState.GENERATING_THUMBNAIL,
        metadata_json={"title": "Idle Safety Video", "description": "Desc", "tags": ["t"], "category_id": "22", "language": "en"},
    )
    repo.transition(video_id, VideoState.WAITING_FOR_THUMBNAIL_APPROVAL, thumbnail_path=str(thumb), thumbnail_version=1)
    return cfg, repo, logger


def test_telegram_idle_timeout_config_default_and_safety_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import sys
    import app.main as app_main

    monkeypatch.delenv("TELEGRAM_IDLE_TIMEOUT_SECONDS", raising=False)
    assert load_config(tmp_path).telegram_idle_timeout_seconds == 1800.0
    monkeypatch.setenv("TELEGRAM_IDLE_TIMEOUT_SECONDS", "900")
    assert load_config(tmp_path).telegram_idle_timeout_seconds == 900.0

    cfg, repo, logger = _seed_inactivity_test_video(tmp_path, monkeypatch, "v_idle")
    rpc_log = tmp_path / "rpcs.jsonl"
    stub = tmp_path / "idle_bridge.py"
    stub.write_text(
        "import json, pathlib, sys\n"
        f"log_path = pathlib.Path({str(rpc_log)!r})\n"
        "print(json.dumps({'type':'ready','bot':'idle_test'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    with log_path.open('a', encoding='utf-8') as f:\n"
        "        f.write(line)\n"
        "    if msg.get('method') == 'quit': break\n"
        "    print(json.dumps({'type':'rpc','id':msg['id'],'ok':True,'result':{'message_id':88}}), flush=True)\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(app_main, "find_or_build_poller", lambda _root, _log=None: [sys.executable, str(stub)])
    capsys.readouterr()

    rc = app_main.wait_for_pending_videos(cfg, repo, logger, timeout_seconds=0.35)
    out = capsys.readouterr().out
    assert rc == 0
    assert "WAIT_TIMED_OUT" in out
    assert repo.get_video("v_idle")["state"] == VideoState.WAITING_FOR_THUMBNAIL_APPROVAL.value
    rpcs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(
        r.get("method") == "call_json"
        and r.get("api_method") == "sendMessage"
        and "Safety stop: No Telegram reply received" in json.dumps(r)
        for r in rpcs
    )
    with app_main.acquire_poller_lock(cfg.data_dir / "poller.lock") as got_lock:
        assert got_lock is True


def test_telegram_activity_resets_inactivity_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    import app.main as app_main

    cfg, repo, logger = _seed_inactivity_test_video(tmp_path, monkeypatch, "v_reset")
    stub = tmp_path / "active_bridge.py"
    stub.write_text(
        "import json, sys, threading, time\n"
        "print(json.dumps({'type':'ready','bot':'reset_test'}), flush=True)\n"
        "def emit_clicks():\n"
        "    for uid, data in [(1, 'thumb_approve:v_reset:v1'), (2, 'video_approve:v_reset'), (3, 'publish_mode:v_reset:public')]:\n"
        "        time.sleep(0.3)\n"
        "        print(json.dumps({'type':'update','update':{'update_id':uid,'_pre_answered':True,'callback_query':{'id':f'cb{uid}','data':data,'message':{'chat':{'id':'12345'}}}}}), flush=True)\n"
        "threading.Thread(target=emit_clicks, daemon=True).start()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'quit': break\n"
        "    print(json.dumps({'type':'rpc','id':msg['id'],'ok':True,'result':{'message_id':89}}), flush=True)\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(app_main, "find_or_build_poller", lambda _root, _log=None: [sys.executable, str(stub)])
    monkeypatch.setattr(app_main, "get_access_token", lambda *a, **kw: "fake-acc")
    monkeypatch.setattr(app_main, "list_scheduled_slots_on_youtube", lambda *a, **kw: set())
    monkeypatch.setattr(app_main, "resumable_upload", lambda *a, **kw: "yt_reset_77")
    monkeypatch.setattr(app_main, "set_youtube_thumbnail", lambda *a, **kw: None)
    capsys.readouterr()

    # 3 clicks spaced 0.30s apart take ~0.90s total (> 0.65s limit), so only timer resets allow completion
    rc = app_main.wait_for_pending_videos(cfg, repo, logger, timeout_seconds=0.65)
    out = capsys.readouterr().out
    assert rc == 0
    assert "WAIT_TIMED_OUT" not in out
    assert "ALL_PENDING_COMPLETED" in out
    rec = repo.get_video("v_reset")
    assert rec["state"] == VideoState.SCHEDULED.value
    assert rec["youtube_video_id"] == "yt_reset_77"
