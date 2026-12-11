from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from app.ai.metadata import MetadataValidationError, validate_metadata
from app.ai.thumbnail import ThumbnailValidationError, generate_thumbnail, select_best_frame, validate_thumbnail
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
    repo = Repository(tmp_path / "test.db")
    assert repo.mark_callback_processed("cb1") is True
    assert repo.mark_callback_processed("cb1") is False
