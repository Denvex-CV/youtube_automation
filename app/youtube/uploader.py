from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo


class YouTubeUploadError(RuntimeError):
    pass


def list_scheduled_slots_on_youtube(access_token: str, tz_name: str = "Asia/Kolkata") -> set[str]:
    """Queries the authenticated channel's scheduled private videos to prevent slot conflicts."""
    slots: set[str] = set()
    tz = ZoneInfo(tz_name)
    try:
        req = urllib.request.Request(
            "https://www.googleapis.com/youtube/v3/channels?part=contentDetails&mine=true",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            ch = json.loads(resp.read().decode("utf-8"))
        items = ch.get("items") or []
        if not items:
            return slots
        uploads_pl = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

        pl_req = urllib.request.Request(
            f"https://www.googleapis.com/youtube/v3/playlistItems?part=contentDetails&playlistId={uploads_pl}&maxResults=25",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(pl_req, timeout=15) as resp:
            pl = json.loads(resp.read().decode("utf-8"))
        ids = [i["contentDetails"]["videoId"] for i in pl.get("items", [])]
        if not ids:
            return slots

        v_req = urllib.request.Request(
            f"https://www.googleapis.com/youtube/v3/videos?part=status&id={','.join(ids)}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        with urllib.request.urlopen(v_req, timeout=15) as resp:
            vids = json.loads(resp.read().decode("utf-8"))
        for v in vids.get("items", []):
            pub = (v.get("status") or {}).get("publishAt")
            if pub:
                dt = datetime.fromisoformat(pub.replace("Z", "+00:00")).astimezone(tz)
                slots.add(dt.strftime("%Y-%m-%dT%H:%M"))
    except Exception:
        return slots
    return slots


def resumable_upload(
    access_token: str,
    file_path: Path,
    metadata: dict[str, Any],
    publish_at_iso: str | None = None,
    session_uri: str | None = None,
    bytes_sent: int = 0,
    chunk_size: int = 4 * 1024 * 1024,
    max_retries: int = 4,
    on_progress: Callable[[str, int], None] | None = None,
    publish_mode: str = "scheduled",
) -> str:
    """Performs chunked resumable upload with exponential backoff and progress persistence."""
    if not file_path.exists():
        raise FileNotFoundError(f"Video file missing for upload: {file_path}")
    total_size = file_path.stat().st_size
    if total_size <= 0:
        raise ValueError("Video file is empty")

    mode = (publish_mode or "scheduled").lower()
    if mode not in {"public", "scheduled", "unlisted"}:
        raise ValueError(f"Unsupported publish_mode: {publish_mode}")
    if mode == "scheduled" and not publish_at_iso:
        raise ValueError("Scheduled upload requires a future publish_at_iso timestamp")

    if not session_uri:
        status_body: dict[str, Any] = {
            "selfDeclaredMadeForKids": bool(metadata.get("made_for_kids", False)),
            "embeddable": True,
            "license": "youtube",
            "publicStatsViewable": True,
        }
        if mode == "scheduled":
            status_body["privacyStatus"] = "private"
            status_body["publishAt"] = publish_at_iso
        elif mode == "public":
            status_body["privacyStatus"] = "public"
        elif mode == "unlisted":
            status_body["privacyStatus"] = "unlisted"

        body: dict[str, Any] = {
            "snippet": {
                "title": metadata["title"][:100],
                "description": metadata["description"],
                "tags": metadata["tags"],
                "categoryId": str(metadata.get("category_id") or "22"),
                "defaultLanguage": metadata.get("language", "en"),
                "defaultAudioLanguage": metadata.get("description_language", metadata.get("language", "en")),
            },
            "status": status_body,
        }
        if metadata.get("ai_disclosure"):
            body["status"]["containsSyntheticMedia"] = True

        init_req = urllib.request.Request(
            "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(total_size),
                "X-Upload-Content-Type": "video/*",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(init_req, timeout=30) as resp:
                session_uri = resp.headers.get("Location") or resp.headers.get("location")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")
            raise YouTubeUploadError(f"YouTube upload init HTTP {exc.code}: {err_body}") from exc
        if not session_uri:
            raise YouTubeUploadError("YouTube upload init did not return a Location session URI")
        if on_progress:
            on_progress(session_uri, 0)

    offset = max(0, bytes_sent)
    with file_path.open("rb") as f:
        while offset < total_size:
            f.seek(offset)
            chunk = f.read(chunk_size)
            end = offset + len(chunk) - 1
            headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{total_size}",
                "Content-Type": "video/*",
            }
            attempt = 0
            while True:
                attempt += 1
                req = urllib.request.Request(session_uri, data=chunk, headers=headers, method="PUT")
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        vid = data.get("id")
                        if not vid:
                            raise YouTubeUploadError(f"Upload finished without video ID: {data}")
                        if on_progress:
                            on_progress(session_uri, total_size)
                        return str(vid)
                except urllib.error.HTTPError as exc:
                    if exc.code == 308:
                        range_hdr = exc.headers.get("Range") or ""
                        if "-" in range_hdr:
                            offset = int(range_hdr.split("-", 1)[1]) + 1
                        else:
                            offset += len(chunk)
                        if on_progress:
                            on_progress(session_uri, offset)
                        break
                    if exc.code in {500, 502, 503, 504} and attempt <= max_retries:
                        time.sleep(min(30, 2 ** attempt))
                        continue
                    err_body = exc.read().decode("utf-8", errors="ignore")
                    raise YouTubeUploadError(f"Upload chunk HTTP {exc.code}: {err_body}") from exc
                except Exception as exc:
                    if attempt <= max_retries:
                        time.sleep(min(30, 2 ** attempt))
                        continue
                    raise YouTubeUploadError(f"Upload chunk network error: {exc}") from exc

    raise YouTubeUploadError("Upload loop exited without returning a video ID")
