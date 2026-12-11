from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Classification:
    video_type: str  # "short" | "long"
    confidence: float
    reason: str


def classify_video(duration: float, width: int, height: int) -> Classification:
    """Classifies video per YouTube Shorts eligibility (<=180s and vertical/square)."""
    is_vertical_or_square = height >= width
    if duration <= 180.0 and is_vertical_or_square:
        conf = 0.98 if height > width and duration <= 60.0 else 0.85
        return Classification("short", conf, f"{width}x{height}, {duration:.1f}s <= 180s")
    return Classification("long", 0.95, f"{width}x{height}, {duration:.1f}s")
