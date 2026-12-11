from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageStat


class ThumbnailValidationError(ValueError):
    pass


def score_frame(image_path: Path) -> float:
    """Scores a candidate frame by contrast/variance while rejecting black or flat frames."""
    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        stat = ImageStat.Stat(rgb)
        mean_luma = sum(stat.mean) / 3.0
        stddev = sum(stat.stddev) / 3.0
        if mean_luma < 15.0 or mean_luma > 245.0:
            return -1.0
        return stddev


def select_best_frame(candidate_paths: list[Path]) -> Path:
    best_path = None
    best_score = -1.0
    for p in candidate_paths:
        if not p.exists():
            continue
        s = score_frame(p)
        if s > best_score:
            best_score = s
            best_path = p
    if best_path is None:
        for p in candidate_paths:
            if p.exists():
                return p
        raise FileNotFoundError("No valid candidate frames available for thumbnail")
    return best_path


def validate_thumbnail(thumb_path: Path) -> None:
    if not thumb_path.exists():
        raise ThumbnailValidationError(f"Thumbnail missing: {thumb_path}")
    size_bytes = thumb_path.stat().st_size
    if size_bytes == 0 or size_bytes > 2 * 1024 * 1024:
        raise ThumbnailValidationError(f"Thumbnail size invalid ({size_bytes} bytes, max 2MB)")
    with Image.open(thumb_path) as img:
        img.verify()
    with Image.open(thumb_path) as img:
        if img.size != (1280, 720):
            raise ThumbnailValidationError(f"Thumbnail dimensions {img.size} != (1280, 720)")


def generate_thumbnail(
    video_id: str,
    version: int,
    candidate_frames: list[str],
    headline: str,
    thumb_dir: Path,
) -> Path:
    thumb_dir.mkdir(parents=True, exist_ok=True)
    best = select_best_frame([Path(p) for p in candidate_frames])
    out_path = thumb_dir / f"{video_id}_v{version}.jpg"

    with Image.open(best) as src:
        img = src.convert("RGB")
        # Crop/scale to exact 1280x720 (16:9) without distortion
        target_ratio = 1280 / 720
        w, h = img.size
        src_ratio = w / h
        if src_ratio > target_ratio:
            new_w = int(h * target_ratio)
            left = (w - new_w) // 2
            img = img.crop((left, 0, left + new_w, h))
        elif src_ratio < target_ratio:
            new_h = int(w / target_ratio)
            top = (h - new_h) // 2
            img = img.crop((0, top, w, top + new_h))
        img = img.resize((1280, 720), Image.Resampling.LANCZOS)
        img = ImageEnhance.Contrast(img).enhance(1.12)
        img = ImageEnhance.Color(img).enhance(1.15)

        draw = ImageDraw.Draw(img, "RGBA")
        draw.rectangle([(0, 540), (1280, 720)], fill=(0, 0, 0, 150))

        text = (headline or "MUST WATCH!").upper()[:36]
        font = None
        for fp in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\impact.ttf"):
            if Path(fp).exists():
                font = ImageFont.truetype(fp, 72)
                break
        if font is None:
            font = ImageFont.load_default()

        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        tx = max(32, (1280 - tw) // 2)
        ty = 630 - th // 2
        draw.text((tx, ty), text, font=font, fill=(253, 224, 71, 255), stroke_width=5, stroke_fill=(0, 0, 0, 255))
        img.save(out_path, format="JPEG", quality=92, optimize=True)

    validate_thumbnail(out_path)
    return out_path
