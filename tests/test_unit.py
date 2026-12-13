from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from app.ai.metadata import MetadataValidationError, validate_metadata
from app.ai.thumbnail import ThumbnailValidationError, generate_thumbnail, select_best_frame, validate_thumbnail
from app.config import load_config
from app.database.models import InvalidStateTransition, VideoState
from app.database.repository import Repository
from app.scanner.validator import compute_sha256, is_safe_child_path
from app.scheduling.scheduler import (
    InvalidScheduleError,
    ScheduleConflictError,
    next_available_slot,
    parse_custom_schedule,
    reserve_or_raise,
)
from app.telegram.callbacks import parse_callback_data
from app.video.classifier import classify_video


def test_path_traversal_blocked(tmp_path: Path) -> None:
    base = tmp_path / "raw"
    base.mkdir()
    assert is_safe_child_path(base, base / "ok.mp4") is True
    assert is_safe_child_path(base, tmp_path / "outside.mp4") is False


def test_sha256_duplicate_detection(tmp_path: Path) -> None:
    a = tmp_path / "a.mp4"
    b = tmp_path / "b_renamed.mp4"
    a.write_bytes(b"identical-video-bytes")
    b.write_bytes(b"identical-video-bytes")
    assert compute_sha256(a) == compute_sha256(b)


def test_video_classification() -> None:
    assert classify_video(45.0, 1080, 1920).video_type == "short"
    assert classify_video(60.0, 1080, 1080).video_type == "short"
    assert classify_video(240.0, 1080, 1920).video_type == "long"
    assert classify_video(45.0, 1920, 1080).video_type == "long"


def test_metadata_validation_and_shorts_timestamp_strip() -> None:
    meta = validate_metadata(
        {
            "title": "Test Title",
            "description": "00:00 Intro\nGreat video explaining everything in detail with a clear call to action.",
            "tags": ["tag1", "TAG1", "tag2", "bad<tag>"],
            "category_id": "27",
            "language": "en",
        },
        video_type="short",
    )
    assert "00:00" not in meta["description"]
    assert meta["tags"] == ["tag1", "tag2", "badtag"]
    with pytest.raises(MetadataValidationError):
        validate_metadata({"title": "x" * 101, "description": "long enough description here", "tags": ["a"]}, "long")


def test_thumbnail_rejects_black_frame_and_validates_1280x720(tmp_path: Path) -> None:
    black = tmp_path / "black.jpg"
    bright = tmp_path / "bright.jpg"
    Image.new("RGB", (640, 360), (0, 0, 0)).save(black)
    img = Image.new("RGB", (1920, 1080), (40, 120, 220))
    for x in range(0, 1920, 20):
        img.putpixel((x, 500), (255, 255, 255))
    img.save(bright)

    chosen = select_best_frame([black, bright])
    assert chosen == bright
    out = generate_thumbnail("vid1", 1, [str(black), str(bright)], "HELLO WORLD", tmp_path / "thumbs")
    validate_thumbnail(out)
    with Image.open(out) as im:
        assert im.size == (1280, 720)


def test_scheduler_before_and_after_9pm(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "test.db")
    tz = ZoneInfo("Asia/Kolkata")

    morning = datetime(2026, 12, 11, 10, 0, tzinfo=tz)
    d1, t1, _ = next_available_slot(repo, "21:00", "Asia/Kolkata", now=morning)
    assert (d1, t1) == ("2026-12-11", "21:00")

    late = datetime(2026, 12, 11, 21, 5, tzinfo=tz)
    d2, t2, _ = next_available_slot(repo, "21:00", "Asia/Kolkata", now=late)
    assert (d2, t2) == ("2026-12-12", "21:00")


def test_custom_schedule_parsing_and_conflicts(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "test.db")
    tz = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 11, 10, 0, tzinfo=tz)

    d, t, dt = parse_custom_schedule("2026-12-15", "21:00", "Asia/Kolkata", now=now)
    assert (d, t) == ("2026-12-15", "21:00")

    d2, t2, _ = parse_custom_schedule("2026-12-15 6:30 PM", "21:00", "Asia/Kolkata", now=now)
    assert (d2, t2) == ("2026-12-15", "18:30")

    with pytest.raises(InvalidScheduleError):
        parse_custom_schedule("2026-12-10", "21:00", "Asia/Kolkata", now=now)

    repo.create_video("v1", "a.mp4", "a.mp4", 10, 1, "h1")
    repo.create_video("v2", "b.mp4", "b.mp4", 10, 1, "h2")
    reserve_or_raise(repo, "v1", d, t, dt)
    with pytest.raises(ScheduleConflictError):
        reserve_or_raise(repo, "v2", d, t, dt)


def test_state_machine_rejects_illegal_transitions(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "test.db")
    repo.create_video("v1", "a.mp4", "a.mp4", 10, 1, "h1")
    with pytest.raises(InvalidStateTransition):
        repo.transition("v1", VideoState.SCHEDULED)


def test_callback_parser_and_deduplication(tmp_path: Path) -> None:
    parsed = parse_callback_data("thumb_approve:abc123:v2")
    assert parsed and parsed.action == "thumb_approve" and parsed.video_id == "abc123" and parsed.version == 2
    vis_parsed = parse_callback_data("publish_mode:abc123:unlisted")
    assert vis_parsed and vis_parsed.action == "publish_mode" and vis_parsed.video_id == "abc123" and vis_parsed.value == "unlisted"
    repo = Repository(tmp_path / "test.db")
    assert repo.mark_callback_processed("cb1") is True
    assert repo.mark_callback_processed("cb1") is False


def test_resumable_upload_visibility_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import urllib.request
    from app.youtube.uploader import resumable_upload

    vid_file = tmp_path / "sample.mp4"
    vid_file.write_bytes(b"0" * 128)
    meta = {
        "title": "Test Video",
        "description": "Full description here",
        "tags": ["test"],
        "category_id": "22",
        "language": "en",
        "made_for_kids": False,
        "ai_disclosure": False,
    }
    captured_statuses: list[dict] = []

    class FakeResp:
        def __init__(self, body: bytes, headers: dict[str, str] | None = None):
            self._body = body
            self.headers = headers or {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return self._body

    def fake_urlopen(req, timeout=30):
        if req.get_method() == "POST":
            payload = json.loads(req.data.decode("utf-8"))
            captured_statuses.append(payload["status"])
            return FakeResp(b"{}", {"Location": "https://upload.example/session1"})
        return FakeResp(json.dumps({"id": "yt_123"}).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert resumable_upload("tok", vid_file, meta, publish_at_iso="2026-12-20T21:00:00+05:30", publish_mode="scheduled") == "yt_123"
    assert resumable_upload("tok", vid_file, meta, publish_at_iso="2026-12-20T21:00:00+05:30", publish_mode="public") == "yt_123"
    assert resumable_upload("tok", vid_file, meta, publish_at_iso="2026-12-20T21:00:00+05:30", publish_mode="unlisted") == "yt_123"

    assert captured_statuses[0]["privacyStatus"] == "private"
    assert captured_statuses[0]["publishAt"] == "2026-12-20T21:00:00+05:30"

    assert captured_statuses[1]["privacyStatus"] == "public"
    assert "publishAt" not in captured_statuses[1]

    assert captured_statuses[2]["privacyStatus"] == "unlisted"
    assert "publishAt" not in captured_statuses[2]


def test_config_loads_five_folders_with_spaces_and_detects_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("RAW_DIR", "THUMB_DIR", "SCHEDULED_DIR", "DENIED_DIR", "ACCEPTED_DIR"):
        monkeypatch.delenv(k, raising=False)

    # Backward compatibility when ACCEPTED_DIR is omitted
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"RAW_DIR={tmp_path / 'My Raw Videos'}\n"
        f"THUMB_DIR={tmp_path / 'My Raw Thumbs'}\n"
        f"SCHEDULED_DIR={tmp_path / 'My Scheduled'}\n"
        f"DENIED_DIR={tmp_path / 'My Denied'}\n",
        encoding="utf-8",
    )
    cfg_compat = load_config(tmp_path)
    assert cfg_compat.raw_dir == (tmp_path / "My Raw Videos").resolve()
    assert cfg_compat.accepted_dir == (tmp_path / "Accepted").resolve()
    assert cfg_compat.validate() == []

    # Explicit ACCEPTED_DIR with spaces
    for k in ("RAW_DIR", "THUMB_DIR", "SCHEDULED_DIR", "DENIED_DIR", "ACCEPTED_DIR"):
        monkeypatch.delenv(k, raising=False)
    env_file.write_text(
        f"RAW_DIR={tmp_path / 'My Raw Videos'}\n"
        f"THUMB_DIR={tmp_path / 'My Raw Thumbs'}\n"
        f"SCHEDULED_DIR={tmp_path / 'My Scheduled'}\n"
        f"DENIED_DIR={tmp_path / 'My Denied'}\n"
        f"ACCEPTED_DIR={tmp_path / 'My Accepted Videos'}\n",
        encoding="utf-8",
    )
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    assert cfg.accepted_dir == (tmp_path / "My Accepted Videos").resolve()
    assert cfg.accepted_dir.is_dir()
    assert cfg.validate() == []

    # Conflict detection when two folders resolve to the same path
    monkeypatch.setenv("ACCEPTED_DIR", str(cfg.raw_dir))
    cfg_conflict = load_config(tmp_path)
    errs = cfg_conflict.validate()
    assert any("Conflicting folder paths" in e for e in errs)


def test_setup_bat_prompts_five_paths_and_preserves_env(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    shutil.copy2(repo_root / "setup.bat", tmp_path / "setup.bat")
    shutil.copy2(repo_root / ".env.example", tmp_path / ".env.example")
    # Create dummy .venv marker so setup.bat skips pip install during test
    venv_scripts = tmp_path / ".venv" / "Scripts"
    venv_scripts.mkdir(parents=True)
    (venv_scripts / "python.exe").write_text("", encoding="utf-8")

    # Verify setup.bat contains all 5 interactive prompts
    bat_src = (tmp_path / "setup.bat").read_text(encoding="utf-8")
    for prompt_var in ("USER_RAW_DIR", "USER_THUMB_DIR", "USER_SCHED_DIR", "USER_DENIED_DIR", "USER_ACCEPTED_DIR"):
        assert f'set /p "{prompt_var}=' in bat_src

    # Pre-existing .env with an unrelated secret & duplicate-free update check
    (tmp_path / ".env").write_text(
        "RAW_DIR=C:\\OldRaw\nTELEGRAM_BOT_TOKEN=keep-this-token\nTIMEZONE=Asia/Kolkata\n",
        encoding="utf-8",
    )

    p_raw = tmp_path / "1 Raw Videos"
    p_thumb = tmp_path / "2 Raw Thumbnails"
    p_sched = tmp_path / "3 Scheduled Videos"
    p_denied = tmp_path / "4 Denied Videos"
    p_accepted = tmp_path / "5 Accepted Videos"

    # Strip trailing 'pause' for non-interactive test execution; pass DEVNULL so set /p keeps env values
    bat_text = bat_src.replace("\npause", "\nrem pause")
    (tmp_path / "setup.bat").write_text(bat_text, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "USER_RAW_DIR": f'"{p_raw}"',
            "USER_THUMB_DIR": str(p_thumb),
            "USER_SCHED_DIR": str(p_sched),
            "USER_DENIED_DIR": str(p_denied),
            "USER_ACCEPTED_DIR": str(p_accepted),
        }
    )
    proc = subprocess.run(
        ["cmd.exe", "/c", str(tmp_path / "setup.bat")],
        cwd=str(tmp_path),
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    for p in (p_raw, p_thumb, p_sched, p_denied, p_accepted):
        assert p.is_dir()

    raw_bytes = (tmp_path / ".env").read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    env_lines = raw_bytes.decode("utf-8").splitlines()
    assert "TELEGRAM_BOT_TOKEN=keep-this-token" in env_lines
    assert "TIMEZONE=Asia/Kolkata" in env_lines
    assert f"RAW_DIR={p_raw}" in env_lines
    assert f"THUMB_DIR={p_thumb}" in env_lines
    assert f"SCHEDULED_DIR={p_sched}" in env_lines
    assert f"DENIED_DIR={p_denied}" in env_lines
    assert f"ACCEPTED_DIR={p_accepted}" in env_lines
    assert sum(1 for l in env_lines if l.startswith("RAW_DIR=")) == 1


def test_telegram_bot_keepalive_reuse_and_bridge_delegation(monkeypatch: pytest.MonkeyPatch) -> None:
    import http.client
    import json
    from unittest.mock import MagicMock
    from app.telegram.bot import TelegramBot

    created_conns = []

    class FakeResp:
        status = 200

        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

    class FakeHTTPSConnection:
        def __init__(self, host, timeout=35.0):
            self.host = host
            self.timeout = timeout
            self.sock = None
            self.requests = 0
            created_conns.append(self)

        def request(self, method, path, body=None, headers=None):
            self.requests += 1
            if self.requests == 3:
                raise http.client.RemoteDisconnected("stale")

        def getresponse(self):
            return FakeResp(json.dumps({"ok": True, "result": {"ok": True}}).encode("utf-8"))

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", FakeHTTPSConnection)
    bot = TelegramBot("tok", "123")
    bot.call_json("getMe", {})
    bot.call_json("getMe", {})
    assert len(created_conns) == 1  # Reused keep-alive TLS connection!

    # Reconnects transparently if keep-alive socket closed remotely
    bot.call_json("getMe", {})
    assert len(created_conns) == 2
    bot.close()

    # Delegates to C# bridge when active
    bridge = MagicMock()
    bridge.is_alive.return_value = True
    bridge.call_json.return_value = {"message_id": 77}
    fast_bot = TelegramBot("tok", "123", bridge=bridge)
    assert fast_bot.send_message("hi") == {"message_id": 77}
    bridge.call_json.assert_called_once()


def test_short_and_long_thumbnail_formats_styles_and_letterbox_trim(tmp_path: Path) -> None:
    from app.ai.thumbnail import extract_active_content

    # Simulate a vertical 720x1280 video frame with thick top/bottom black letterboxes
    f1 = tmp_path / "letterbox_1.jpg"
    f2 = tmp_path / "letterbox_2.jpg"
    for fp, fill in ((f1, (20, 180, 120)), (f2, (220, 90, 40))):
        canvas = Image.new("RGB", (720, 1280), (0, 0, 0))
        strip = Image.new("RGB", (720, 380), fill)
        canvas.paste(strip, (0, 450))
        canvas.save(fp)

    with Image.open(f1) as im:
        trimmed, heavy = extract_active_content(im)
        assert heavy is True
        assert trimmed.size[1] < 420

    # Short format generates 720x1280 across auto/multi_frame/poster_card/graphic_typographic
    assert classify_video(40.0, 720, 1280).thumbnail_size == (720, 1280)
    assert classify_video(240.0, 1920, 1080).thumbnail_size == (1280, 720)
    for ver, style in enumerate(("multi_frame", "poster_card", "graphic_typographic"), start=1):
        out_short = generate_thumbnail(
            "short_demo",
            ver,
            [str(f1), str(f2)],
            "SHORTS HOOK TEST",
            tmp_path / "thumbs",
            video_type="short",
            thumbnail_style=style,
            thumbnail_badge="NEW EDIT",
            thumbnail_accent="#10B981",
        )
        validate_thumbnail(out_short, video_type="short")
        with Image.open(out_short) as sim:
            assert sim.size == (720, 1280)

    # Custom artwork path supported for long 1280x720
    custom = tmp_path / "custom_bg.png"
    Image.new("RGB", (1024, 1024), (30, 80, 200)).save(custom)
    out_custom = generate_thumbnail(
        "long_custom",
        1,
        [],
        "LONG VIDEO TITLE",
        tmp_path / "thumbs",
        video_type="long",
        custom_thumbnail_path=custom,
    )
    validate_thumbnail(out_custom, video_type="long")
    with Image.open(out_custom) as lim:
        assert lim.size == (1280, 720)


def test_cloudflare_ai_background_schema_and_flux_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import urllib.error
    import urllib.request
    from app.ai.thumbnail import generate_ai_background

    seen_calls: list[tuple[str, dict]] = []
    png_buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 120, 90)).save(png_buf, format="PNG")
    fake_bytes = png_buf.getvalue()

    class FakeResp:
        def __init__(self, payload_bytes: bytes, ct: str):
            self._b = payload_bytes
            self.headers = {"Content-Type": ct}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._b

    def fake_urlopen(req, timeout=45):
        body = json.loads(req.data.decode("utf-8"))
        seen_calls.append((req.full_url, body))
        if "phoenix-1.0" in req.full_url:
            raise urllib.error.URLError("simulated timeout on primary")
        import base64
        return FakeResp(json.dumps({"result": {"image": base64.b64encode(fake_bytes).decode()}}).encode(), "application/json")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = generate_ai_background(
        "glowing emerald cyber mask",
        720,
        1280,
        tmp_path / "bg.png",
        cloudflare_account_id="acct123",
        cloudflare_api_token="tok123",
    )
    assert out and out.exists()
    assert "phoenix-1.0" in seen_calls[0][0]
    assert seen_calls[0][1]["width"] == 720 and seen_calls[0][1]["height"] == 1280
    assert "flux-1-schnell" in seen_calls[1][0]
    assert "width" not in seen_calls[1][1] and seen_calls[1][1]["steps"] == 6


def test_inspector_passes_safe_end_below_duration_to_video_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    from app.config import load_config
    from app.video.inspector import inspect_video

    vu_dir = tmp_path / "vu"
    helpers = vu_dir / "helpers"
    helpers.mkdir(parents=True)
    (helpers / "timeline_view.py").write_text("# stub", encoding="utf-8")
    monkeypatch.setenv("VIDEO_USE_DIR", str(vu_dir))
    cfg = load_config(tmp_path)

    captured_cmds: list[list[str]] = []

    class FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured_cmds.append([str(x) for x in cmd])
        if "-o" in cmd:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"png")
        else:
            Path(cmd[-1]).write_bytes(b"jpg")
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    insp = inspect_video(tmp_path / "v.mp4", {"duration": 50.2, "width": 1080, "height": 1920}, cfg, tmp_path / "work")
    assert insp["used_video_use"] is True
    vu_cmd = captured_cmds[0]
    end_arg = float(vu_cmd[vu_cmd.index("0") + 1])
    assert 49.0 <= end_arg < 50.2
    assert "--n-frames" in vu_cmd and vu_cmd[vu_cmd.index("--n-frames") + 1] == "12"


def test_youtube_thumbnail_waits_for_processing_and_detects_mime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import json
    import time
    import urllib.request
    from PIL import Image
    from app.youtube.thumbnails import ThumbnailUploadError, set_youtube_thumbnail, wait_for_video_processing

    jpg_thumb = tmp_path / "thumb.jpg"
    png_thumb = tmp_path / "thumb.png"
    im = Image.new("RGB", (720, 1280), (20, 180, 120))
    im.save(jpg_thumb, format="JPEG")
    im.save(png_thumb, format="PNG")

    calls: list[tuple[str, str, str | None]] = []
    poll_states = iter(["processing", "succeeded"])

    class FakeResp:
        def __init__(self, payload: dict):
            self._b = json.dumps(payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return self._b

    def fake_urlopen(req, timeout=30):
        method = req.get_method()
        url = req.full_url
        ct = req.get_header("Content-type")
        calls.append((method, url, ct))
        if "part=processingDetails" in url:
            st = next(poll_states, "succeeded")
            return FakeResp({"items": [{"processingDetails": {"processingStatus": st}, "status": {"uploadStatus": "processed"}}]})
        if "/thumbnails/set" in url:
            return FakeResp({"items": [{"default": {"url": "https://i9.ytimg.com/vi/abc/default.jpg"}}]})
        if "part=snippet" in url:
            return FakeResp({"items": [{"snippet": {"thumbnails": {"default": {"url": "https://i9.ytimg.com/vi/abc/default.jpg"}}}}]})
        raise AssertionError(f"Unexpected request: {method} {url}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    res_jpg = set_youtube_thumbnail("tok", "vid_1", jpg_thumb, poll_interval=0.01)
    assert res_jpg["items"]
    assert [c[0] for c in calls] == ["GET", "GET", "POST", "GET"]
    assert "part=processingDetails" in calls[0][1] and "part=processingDetails" in calls[1][1]
    assert "/thumbnails/set" in calls[2][1] and calls[2][2] == "image/jpeg"
    assert "part=snippet" in calls[3][1]

    calls.clear()
    poll_states = iter(["succeeded"])
    res_png = set_youtube_thumbnail("tok", "vid_2", png_thumb, poll_interval=0.01)
    assert res_png["items"]
    assert calls[1][2] == "image/png"

    # Reject empty / >2MB payloads cleanly and surface failed processing early
    bad_empty = tmp_path / "empty.jpg"
    bad_empty.write_bytes(b"xx")
    with pytest.raises(ThumbnailUploadError):
        set_youtube_thumbnail("tok", "vid_3", bad_empty)

    def fail_proc_urlopen(req, timeout=30):
        return FakeResp({"items": [{"processingDetails": {"processingStatus": "failed"}, "status": {"uploadStatus": "failed"}}]})

    monkeypatch.setattr(urllib.request, "urlopen", fail_proc_urlopen)
    with pytest.raises(ThumbnailUploadError):
        wait_for_video_processing("tok", "vid_fail", timeout_seconds=5.0, poll_interval=0.01)


def test_thumbnail_regenerate_produces_distinct_frames_styles_and_ai_seeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import io
    import json
    import urllib.request
    from unittest.mock import MagicMock
    from PIL import Image, ImageDraw
    from app.ai.thumbnail import generate_ai_background, select_frame_for_variant
    from app.config import load_config
    from app.database.models import VideoState
    from app.database.repository import Repository
    from app.telegram.approvals import handle_telegram_update
    from app.telegram.bot import TelegramBot

    frames: list[Path] = []
    colors = [(220, 40, 40), (30, 190, 80), (40, 120, 235), (235, 190, 30)]
    for i, c in enumerate(colors):
        fp = tmp_path / f"frame_{i}.jpg"
        im = Image.new("RGB", (720, 1280), (20, 20, 25))
        d = ImageDraw.Draw(im)
        d.rectangle([80 + i * 25, 250 + i * 40, 560, 820], fill=c)
        d.ellipse([150, 300 + i * 30, 450, 600 + i * 30], fill=(255, 255, 255))
        im.save(fp)
        frames.append(fp)

    picked = [select_frame_for_variant(frames, variant=v) for v in (1, 2, 3, 4)]
    assert len(set(picked)) == 4

    monkeypatch.setenv("RAW_DIR", str(tmp_path / "RAW"))
    monkeypatch.setenv("THUMB_DIR", str(tmp_path / "Thumbs"))
    monkeypatch.setenv("SCHEDULED_DIR", str(tmp_path / "Sched"))
    monkeypatch.setenv("DENIED_DIR", str(tmp_path / "Denied"))
    monkeypatch.setenv("ACCEPTED_DIR", str(tmp_path / "Accepted"))
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    repo = Repository(cfg.db_path)

    meta = {
        "title": "Regen Check",
        "description": "Long enough description for validation check.",
        "tags": ["test"],
        "category_id": "24",
        "language": "en",
        "thumbnail_headline": "LOST THE TRADE",
        "thumbnail_badge": "TUNA",
        "thumbnail_style": "high_contrast",
        "thumbnail_accent": "#84CC16",
        "thumbnail_prompt": "neon blender chart",
        "summary": "Demo",
    }
    v1_path = generate_thumbnail(
        "vid_rg",
        1,
        [str(p) for p in frames],
        meta["thumbnail_headline"],
        cfg.thumb_dir,
        video_type="short",
        thumbnail_style=meta["thumbnail_style"],
        thumbnail_badge=meta["thumbnail_badge"],
        thumbnail_accent=meta["thumbnail_accent"],
    )
    repo.create_video("vid_rg", str(cfg.raw_dir / "v.mp4"), "v.mp4", 10, 1, "hrg")
    repo.transition("vid_rg", VideoState.WAITING_FOR_FILE_STABILITY)
    repo.transition("vid_rg", VideoState.INSPECTING)
    repo.transition(
        "vid_rg",
        VideoState.GENERATING_METADATA,
        video_type="short",
        probe_json={"duration": 30.0},
        inspection_json={"video_type": "short", "candidate_frames": [str(p) for p in frames]},
    )
    repo.transition("vid_rg", VideoState.GENERATING_THUMBNAIL, metadata_json=meta)
    repo.transition("vid_rg", VideoState.WAITING_FOR_THUMBNAIL_APPROVAL, thumbnail_path=str(v1_path), thumbnail_version=1)

    bot = TelegramBot("tok", "12345")
    bot.send_photo = MagicMock(return_value={"message_id": 200})
    bot.send_message = MagicMock(return_value={"message_id": 201})
    bot.answer_callback = MagicMock()
    bot.clear_buttons = MagicMock()

    out_paths = [v1_path]
    for prev_ver in (1, 2, 3):
        res = handle_telegram_update(
            {"callback_query": {"id": f"rg{prev_ver}", "data": f"thumb_regen:vid_rg:v{prev_ver}", "message": {"chat": {"id": "12345"}}}},
            bot,
            repo,
            cfg,
        )
        assert res == f"thumb_regen:vid_rg"
        rec = repo.get_video("vid_rg")
        assert int(rec["thumbnail_version"]) == prev_ver + 1
        out_paths.append(Path(rec["thumbnail_path"]))

    hashes = {hashlib.sha256(p.read_bytes()).hexdigest() for p in out_paths}
    assert len(hashes) == 4
    for p in out_paths:
        validate_thumbnail(p, video_type="short")

    # Verify AI background regeneration injects distinct seeds, prompt variation, and model rotation
    ai_calls: list[tuple[str, dict]] = []
    png_buf = io.BytesIO()
    Image.effect_noise((128, 128), 35.0).convert("RGB").save(png_buf, format="PNG")
    fake_bytes = png_buf.getvalue()
    assert len(fake_bytes) > 1000

    class FakeResp:
        def __init__(self, b: bytes):
            self._b = b
            self.headers = {"Content-Type": "image/png"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return self._b

    def fake_urlopen(req, timeout=45):
        ai_calls.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return FakeResp(fake_bytes)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    generate_ai_background("neon blender", 720, 1280, tmp_path / "a1.png", cloudflare_account_id="acc", cloudflare_api_token="tok", variant=1)
    generate_ai_background("neon blender", 720, 1280, tmp_path / "a2.png", cloudflare_account_id="acc", cloudflare_api_token="tok", variant=2)
    generate_ai_background("neon blender", 720, 1280, tmp_path / "a3.png", cloudflare_account_id="acc", cloudflare_api_token="tok", variant=3)
    assert "phoenix-1.0" in ai_calls[0][0] and "seed" not in ai_calls[0][1]
    assert "flux-1-schnell" in ai_calls[1][0] and isinstance(ai_calls[1][1].get("seed"), int)
    assert ai_calls[1][1]["prompt"] != ai_calls[0][1]["prompt"]
    assert "lucid-origin" in ai_calls[2][0] and isinstance(ai_calls[2][1].get("seed"), int)
    assert ai_calls[2][1]["prompt"] != ai_calls[1][1]["prompt"]
