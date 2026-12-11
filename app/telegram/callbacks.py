from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ParsedCallback:
    action: str
    video_id: str
    version: int | None = None


def parse_callback_data(data: str) -> ParsedCallback | None:
    parts = (data or "").split(":")
    if len(parts) < 2:
        return None
    action, video_id = parts[0], parts[1]
    version = int(parts[2][1:]) if len(parts) >= 3 and parts[2].startswith("v") and parts[2][1:].isdigit() else None
    return ParsedCallback(action=action, video_id=video_id, version=version)
