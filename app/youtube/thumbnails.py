from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024


class ThumbnailUploadError(RuntimeError):
    pass


def _detect_thumbnail_mime(thumb_path: Path, data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n") or thumb_path.suffix.lower() == ".png":
        return "image/png"
    if data.startswith(b"\xff\xd8\xff") or thumb_path.suffix.lower() in {".jpg", ".jpeg"}:
        return "image/jpeg"
    raise ThumbnailUploadError(f"Unsupported thumbnail image format for {thumb_path.name}; expected JPEG or PNG")


def _validate_thumbnail_payload(thumb_path: Path, data: bytes) -> str:
    if len(data) <= 4 or len(data) > MAX_THUMBNAIL_BYTES:
        raise ThumbnailUploadError(
            f"Thumbnail size invalid ({len(data)} bytes); must be between 5 bytes and 2 MiB"
        )
    return _detect_thumbnail_mime(thumb_path, data)


def _fetch_video_resource(access_token: str, video_id: str, parts: str) -> dict[str, Any]:
    req = urllib.request.Request(
        f"https://www.googleapis.com/youtube/v3/videos?part={parts}&id={video_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    items = payload.get("items") or []
    return items[0] if items else {}


def wait_for_video_processing(
    access_token: str,
    video_id: str,
    timeout_seconds: float = 300.0,
    poll_interval: float = 3.0,
) -> str:
    """Polls YouTube until processingDetails.processingStatus == 'succeeded' so Shorts thumbnails stick."""
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    last_status = "unknown"
    while True:
        try:
            item = _fetch_video_resource(access_token, video_id, "processingDetails,status")
            if item:
                upload_status = str((item.get("status") or {}).get("uploadStatus") or "").lower()
                proc_status = str((item.get("processingDetails") or {}).get("processingStatus") or "").lower()
                if upload_status in {"failed", "rejected", "deleted"} or proc_status in {"failed", "terminated"}:
                    raise ThumbnailUploadError(
                        f"YouTube processing failed for {video_id} (uploadStatus={upload_status or 'unknown'}, processingStatus={proc_status or 'unknown'})"
                    )
                if proc_status == "succeeded":
                    return "succeeded"
                if proc_status:
                    last_status = proc_status
        except ThumbnailUploadError:
            raise
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code not in {500, 502, 503, 504}:
                err = exc.read().decode("utf-8", errors="ignore")
                raise ThumbnailUploadError(f"videos.list HTTP {exc.code} while waiting for processing: {err}") from exc

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return last_status
        time.sleep(min(max(0.01, poll_interval), remaining))


def verify_youtube_thumbnail(access_token: str, video_id: str) -> dict[str, Any]:
    """Confirms YouTube's video resource reports non-empty snippet.thumbnails after upload."""
    item = _fetch_video_resource(access_token, video_id, "snippet")
    thumbs = (item.get("snippet") or {}).get("thumbnails") or {}
    if not thumbs:
        raise ThumbnailUploadError(f"YouTube video {video_id} still has empty snippet.thumbnails after thumbnails.set")
    return thumbs


def set_youtube_thumbnail(
    access_token: str,
    video_id: str,
    thumb_path: Path,
    *,
    wait_for_processing: bool = True,
    processing_timeout_seconds: float = 300.0,
    poll_interval: float = 3.0,
    verify_after: bool = True,
    max_retries: int = 3,
) -> dict:
    if not thumb_path.exists():
        raise FileNotFoundError(f"Thumbnail file missing: {thumb_path}")
    data = thumb_path.read_bytes()
    mime_type = _validate_thumbnail_payload(thumb_path, data)

    if wait_for_processing:
        wait_for_video_processing(
            access_token,
            video_id,
            timeout_seconds=processing_timeout_seconds,
            poll_interval=poll_interval,
        )

    url = f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=media"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": mime_type,
        "Content-Length": str(len(data)),
    }
    res: dict | None = None
    for attempt in range(1, max(1, max_retries) + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                break
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="ignore")
            if exc.code in {500, 502, 503, 504} and attempt < max_retries:
                time.sleep(min(15.0, 2.0**attempt))
                continue
            raise ThumbnailUploadError(f"thumbnails.set HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            if attempt < max_retries:
                time.sleep(min(15.0, 2.0**attempt))
                continue
            raise ThumbnailUploadError(f"thumbnails.set network error: {exc}") from exc

    if not res or not res.get("items"):
        raise ThumbnailUploadError(f"thumbnails.set returned empty items: {res}")
    if verify_after:
        verify_youtube_thumbnail(access_token, video_id)
    return res
