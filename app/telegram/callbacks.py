from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ParsedCallback:
    action: str
    video_id: str
    version: int | None = None
    value: str | None = None


def parse_callback_data(data: str) -> ParsedCallback | None:
    parts = (data or "").split(":")
    if len(parts) < 2:
        return None
    action, video_id = parts[0], parts[1]
    raw_extra = parts[2] if len(parts) >= 3 else None
    version = int(raw_extra[1:]) if raw_extra and raw_extra.startswith("v") and raw_extra[1:].isdigit() else None
    return ParsedCallback(action=action, video_id=video_id, version=version, value=raw_extra)
