from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path


class ThumbnailUploadError(RuntimeError):
    pass


def set_youtube_thumbnail(access_token: str, video_id: str, thumb_path: Path) -> dict:
    if not thumb_path.exists():
        raise FileNotFoundError(f"Thumbnail file missing: {thumb_path}")
    data = thumb_path.read_bytes()
    req = urllib.request.Request(
        f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=media",
        data=data,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "image/jpeg",
            "Content-Length": str(len(data)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if not res.get("items"):
                raise ThumbnailUploadError(f"thumbnails.set returned empty items: {res}")
            return res
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="ignore")
        raise ThumbnailUploadError(f"thumbnails.set HTTP {exc.code}: {err}") from exc
