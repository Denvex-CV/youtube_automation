from __future__ import annotations

import re
from typing import Any

VALID_THUMBNAIL_STYLES = {"auto", "multi_frame", "poster_card", "graphic_typographic", "clean_hero"}

VALID_CATEGORIES = {"1", "2", "10", "15", "17", "19", "20", "22", "23", "24", "25", "26", "27", "28", "29"}


class MetadataValidationError(ValueError):
    pass


def validate_metadata(meta: dict[str, Any], video_type: str, made_for_kids_policy: bool = False) -> dict[str, Any]:
    title = str(meta.get("title") or "").strip()
    title = re.sub(r"\s+", " ", title).strip()
    if not title or len(title) > 100:
        raise MetadataValidationError(f"Title invalid length ({len(title)}): must be 1..100 chars")

    description = str(meta.get("description") or "").strip()
    if len(description) < 40:
        raise MetadataValidationError("Description is too short (< 40 chars)")
    if video_type == "short" and re.search(r"\b\d{1,2}:\d{2}\b", description):
        description = re.sub(r"^\s*\d{1,2}:\d{2}\s+.*$", "", description, flags=re.MULTILINE).strip()

    raw_tags = meta.get("tags") or []
    if not isinstance(raw_tags, list):
        raise MetadataValidationError("Tags must be a list")
    tags: list[str] = []
    total_chars = 0
    seen: set[str] = set()
    for t in raw_tags:
        clean = re.sub(r"[<>]", "", str(t)).strip()
        if not clean or clean.lower() in seen:
            continue
        added = len(clean) + (1 if tags else 0)
        if total_chars + added > 480:
            break
        seen.add(clean.lower())
        tags.append(clean)
        total_chars += added
    if not tags:
        raise MetadataValidationError("At least 1 valid tag is required")

    cat = str(meta.get("category_id") or "22")
    if cat not in VALID_CATEGORIES:
        raise MetadataValidationError(f"Invalid YouTube category_id: {cat}")

    lang = str(meta.get("language") or "en").strip().lower()
    if not re.match(r"^[a-z]{2}(-[a-z0-9]{2,4})?$", lang):
        raise MetadataValidationError(f"Invalid language code: {lang}")

    style_raw = str(meta.get("thumbnail_style") or "auto").strip().lower()
    thumb_style = style_raw if style_raw in VALID_THUMBNAIL_STYLES else "auto"
    raw_frame_picks = meta.get("thumbnail_frames")
    frame_picks: list[int] = []
    if isinstance(raw_frame_picks, list):
        frame_picks = [int(i) for i in raw_frame_picks if isinstance(i, int) and 0 <= i < 12][:4]

    return {
        "title": title,
        "title_candidates": [str(c).strip()[:100] for c in (meta.get("title_candidates") or [title])[:3]],
        "description": description,
        "tags": tags,
        "category_id": cat,
        "language": lang,
        "description_language": str(meta.get("description_language") or lang).strip().lower(),
        "ai_disclosure": bool(meta.get("ai_disclosure", False)),
        "made_for_kids": bool(made_for_kids_policy),
        "thumbnail_headline": str(meta.get("thumbnail_headline") or title[:32]).strip()[:36],
        "thumbnail_badge": str(meta.get("thumbnail_badge") or ("SHORTS" if video_type == "short" else "WATCH NOW")).strip()[:20],
        "thumbnail_style": thumb_style,
        "thumbnail_frames": frame_picks,
        "thumbnail_prompt": str(meta.get("thumbnail_prompt") or "").strip()[:500],
        "thumbnail_accent": str(meta.get("thumbnail_accent") or "").strip()[:24],
        "custom_thumbnail_path": str(meta.get("custom_thumbnail_path") or "").strip(),
        "thumbnail_overlay_text": bool(meta.get("thumbnail_overlay_text", True)),
        "summary": str(meta.get("summary") or description[:180]).strip(),
    }
