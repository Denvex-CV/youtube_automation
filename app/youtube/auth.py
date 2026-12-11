from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class YouTubeAuthError(RuntimeError):
    pass


def get_access_token(token_file: Path, client_id: str, client_secret: str) -> str:
    if not token_file.exists():
        raise YouTubeAuthError(f"YouTube OAuth token file missing: {token_file}")
    if not client_id or not client_secret:
        raise YouTubeAuthError("Missing YT_CLIENT_ID or YT_CLIENT_SECRET")

    tok: dict[str, Any] = json.loads(token_file.read_text(encoding="utf-8"))
    refresh_token = tok.get("refresh_token")
    if not refresh_token:
        raise YouTubeAuthError("Missing refresh_token in YouTube token file")

    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise YouTubeAuthError(f"YouTube token refresh failed: {exc}") from exc

    access_token = data.get("access_token")
    if not access_token:
        raise YouTubeAuthError("YouTube token refresh returned no access_token")
    return str(access_token)
