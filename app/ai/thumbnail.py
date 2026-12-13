from __future__ import annotations

import base64
import json
import logging
import math
import random
import re
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageStat

logger = logging.getLogger("yt_auto")

TARGET_SIZES: dict[str, tuple[int, int]] = {
    "short": (720, 1280),
    "long": (1280, 720),
}

STYLE_ROTATION: tuple[str, ...] = ("multi_frame", "poster_card", "clean_hero", "graphic_typographic")

_AI_VARIATION_CUES: tuple[str, ...] = (
    "fresh alternate composition, dynamic wide-angle hero shot, dramatic side lighting",
    "bold close-up focal perspective, high-contrast neon rim lighting, vibrant mood",
    "cinematic low-angle viewpoint, intense depth of field, striking color contrast",
    "diagonal action framing, bright studio spotlights, expressive energetic composition",
)

_REGEN_ACCENTS: tuple[str, ...] = ("#FACC15", "#10B981", "#38BDF8", "#F43F5E", "#A855F7", "#FB923C")


class ThumbnailValidationError(ValueError):
    pass


def target_size_for_type(video_type: str = "long") -> tuple[int, int]:
    return TARGET_SIZES.get((video_type or "long").lower(), TARGET_SIZES["long"])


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


def select_frame_for_variant(candidate_paths: list[Path], variant: int = 1) -> Path:
    """Picks the highest-scoring frame for v1 and steps through distinct ranked frames on v2+."""
    existing = [p for p in candidate_paths if p.exists()]
    if not existing:
        raise FileNotFoundError("No valid candidate frames available for thumbnail")
    if variant <= 1 or len(existing) == 1:
        return select_best_frame(existing)

    scored = [(score_frame(p), idx, p) for idx, p in enumerate(existing)]
    valid = [item for item in scored if item[0] > 0]
    pool = valid if valid else scored
    ranked = [item[2] for item in sorted(pool, key=lambda x: (-x[0], x[1]))]
    return ranked[(variant - 1) % len(ranked)]


def select_diverse_frames(candidate_paths: list[Path], limit: int = 3, variant: int = 1) -> list[Path]:
    """Selects valid non-black frames spread across the video timeline, varying offset per variant."""
    valid = [p for p in candidate_paths if p.exists() and score_frame(p) > 0]
    if not valid:
        existing = [p for p in candidate_paths if p.exists()]
        if not existing:
            raise FileNotFoundError("No valid candidate frames available for thumbnail")
        valid = existing
    if len(valid) <= limit:
        shift = (max(0, variant - 1)) % len(valid)
        return valid[shift:] + valid[:shift]
    shift = (max(0, variant - 1)) % len(valid)
    rotated = valid[shift:] + valid[:shift]
    step = (len(rotated) - 1) / max(1, limit - 1)
    picks: list[Path] = []
    seen: set[int] = set()
    for i in range(limit):
        idx = min(len(rotated) - 1, round(i * step))
        if idx not in seen:
            picks.append(rotated[idx])
            seen.add(idx)
    return picks


def validate_thumbnail(thumb_path: Path, video_type: str = "long") -> None:
    if not thumb_path.exists():
        raise ThumbnailValidationError(f"Thumbnail missing: {thumb_path}")
    size_bytes = thumb_path.stat().st_size
    if size_bytes == 0 or size_bytes > 2 * 1024 * 1024:
        raise ThumbnailValidationError(f"Thumbnail size invalid ({size_bytes} bytes, max 2MB)")
    with Image.open(thumb_path) as img:
        img.verify()
    expected = target_size_for_type(video_type)
    with Image.open(thumb_path) as img:
        if img.size != expected:
            raise ThumbnailValidationError(f"Thumbnail dimensions {img.size} != {expected} for {video_type}")


def _parse_hex_color(hex_str: str | None, default: tuple[int, int, int]) -> tuple[int, int, int]:
    if not hex_str:
        return default
    m = re.match(r"^#?([0-9a-fA-F]{6})$", hex_str.strip())
    if not m:
        return default
    raw = m.group(1)
    return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))


def _contrast_text_on_accent(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    luma = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    return (15, 23, 42) if luma > 150 else (255, 255, 255)


def generate_ai_background(
    prompt: str,
    width: int,
    height: int,
    out_raw_path: Path,
    *,
    cloudflare_account_id: str = "",
    cloudflare_api_token: str = "",
    hf_token: str = "",
    variant: int = 1,
    seed: int | None = None,
) -> Path | None:
    """Optionally generates AI artwork using free zero-credit-card providers when configured."""
    base_prompt = prompt.strip()
    if not base_prompt:
        return None
    out_raw_path.parent.mkdir(parents=True, exist_ok=True)

    eff_variant = max(1, int(variant))
    eff_seed = seed if seed is not None else (None if eff_variant <= 1 else random.SystemRandom().randint(1, 2_147_483_647))
    eff_prompt = (
        base_prompt
        if eff_variant <= 1
        else f"{base_prompt}, {_AI_VARIATION_CUES[(eff_variant - 2) % len(_AI_VARIATION_CUES)]}"
    )

    # 1. Cloudflare Workers AI (free 10k Neurons/day, no credit card)
    if cloudflare_account_id and cloudflare_api_token:
        phoenix_body: dict[str, object] = {
            "prompt": eff_prompt,
            "negative_prompt": "text, watermark, subtitle, logo, blurry, distorted",
            "width": width,
            "height": height,
            "num_steps": 16,
        }
        flux_body: dict[str, object] = {"prompt": eff_prompt, "steps": 6}
        lucid_body: dict[str, object] = {"prompt": eff_prompt, "width": width, "height": height, "steps": 20}
        if eff_seed is not None:
            phoenix_body["seed"] = eff_seed
            flux_body["seed"] = eff_seed
            lucid_body["seed"] = eff_seed

        cf_attempts: list[tuple[str, dict[str, object]]] = [
            ("@cf/leonardo/phoenix-1.0", phoenix_body),
            ("@cf/black-forest-labs/flux-1-schnell", flux_body),
            ("@cf/leonardo/lucid-origin", lucid_body),
        ]
        if eff_variant > 1:
            rot = (eff_variant - 1) % len(cf_attempts)
            cf_attempts = cf_attempts[rot:] + cf_attempts[:rot]

        for cf_model, body in cf_attempts:
            url = f"https://api.cloudflare.com/client/v4/accounts/{cloudflare_account_id}/ai/run/{cf_model}"
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": f"Bearer {cloudflare_api_token}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    raw = resp.read()
                ct = (resp.headers.get("Content-Type") or "").lower()
                if "json" in ct:
                    parsed = json.loads(raw.decode("utf-8"))
                    b64_img = (parsed.get("result") or {}).get("image")
                    if b64_img:
                        out_raw_path.write_bytes(base64.b64decode(b64_img))
                        return out_raw_path
                elif len(raw) > 1000:
                    out_raw_path.write_bytes(raw)
                    return out_raw_path
            except urllib.error.HTTPError as exc:
                err_txt = exc.read().decode("utf-8", errors="ignore")[:200]
                logger.warning("Cloudflare AI %s returned HTTP %s: %s", cf_model, exc.code, err_txt)
                continue
            except Exception as exc:
                logger.warning("Cloudflare AI %s failed: %s", cf_model, exc)
                continue

    # 2. Hugging Face Inference Providers (optional HF_TOKEN with credits)
    if hf_token:
        url = "https://router.huggingface.co/fal-ai/fal-ai/flux/schnell"
        img_size = "portrait_16_9" if height > width else "landscape_16_9"
        hf_payload: dict[str, object] = {"prompt": eff_prompt, "image_size": img_size}
        if eff_seed is not None:
            hf_payload["seed"] = eff_seed
        req = urllib.request.Request(
            url,
            data=json.dumps(hf_payload).encode("utf-8"),
            headers={"Authorization": f"Bearer {hf_token}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read()
            if len(raw) > 1000 and raw[:1] != b"{":
                out_raw_path.write_bytes(raw)
                return out_raw_path
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="ignore")[:200]
            logger.warning("Hugging Face image generation returned HTTP %s: %s", exc.code, err_txt)
        except Exception as exc:
            logger.warning("Hugging Face image generation failed: %s", exc)

    return None


def extract_active_content(img: Image.Image) -> tuple[Image.Image, bool]:
    """Finds the largest contiguous non-black visual strip, trimming letterbox & caption margins."""
    w, h = img.size
    if h < 80 or w < 80:
        return img, False
    gray = img.convert("L").resize((64, h), Image.Resampling.BILINEAR)
    px = gray.load()
    active_rows: list[bool] = []
    for y in range(h):
        row_vals = [px[x, y] for x in range(64)]
        mean = sum(row_vals) / 64.0
        max_v = max(row_vals)
        active_rows.append(mean > 14.0 or max_v > 48)

    bands: list[tuple[int, int]] = []
    start: int | None = None
    for y, is_active in enumerate(active_rows):
        if is_active and start is None:
            start = y
        elif not is_active and start is not None:
            if y - start >= max(24, int(h * 0.14)):
                bands.append((start, y))
            start = None
    if start is not None and h - start >= max(24, int(h * 0.14)):
        bands.append((start, h))

    if not bands:
        return img, False

    y0, y1 = max(bands, key=lambda b: b[1] - b[0])
    had_heavy_letterbox = (y1 - y0) < int(h * 0.78)
    # Trim edge artifacts by 2px if bounded tightly
    pad_y = min(4, max(0, (y1 - y0) // 40))
    return img.crop((0, y0 + pad_y, w, y1 - pad_y)), had_heavy_letterbox


def _crop_to_target(img: Image.Image, target_w: int, target_h: int, focus: str = "center") -> Image.Image:
    target_ratio = target_w / target_h
    w, h = img.size
    src_ratio = w / h
    if src_ratio > target_ratio:
        new_w = max(1, int(h * target_ratio))
        left = (w - new_w) // 2
        img = img.crop((left, 0, left + new_w, h))
    elif src_ratio < target_ratio:
        new_h = max(1, int(w / target_ratio))
        top = int((h - new_h) * (0.18 if focus == "upper" else 0.82 if focus == "lower" else 0.5))
        top = max(0, min(h - new_h, top))
        img = img.crop((0, top, w, top + new_h))
    return img.resize((target_w, target_h), Image.Resampling.LANCZOS)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fp in (
        r"C:\Windows\Fonts\impact.ttf",
        r"C:\Windows\Fonts\seguiblk.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ):
        if Path(fp).exists():
            return ImageFont.truetype(fp, size)
    return ImageFont.load_default()


def _wrap_headline(draw: ImageDraw.ImageDraw, text: str, max_w: int, start_size: int) -> tuple[list[str], ImageFont.ImageFont]:
    words = [w for w in (text or "MUST WATCH!").upper().split() if w]
    if not words:
        words = ["MUST", "WATCH!"]
    for fsize in range(start_size, 28, -4):
        font = _load_font(fsize)
        lines: list[str] = []
        cur: list[str] = []
        for w in words:
            trial = " ".join(cur + [w])
            bbox = draw.textbbox((0, 0), trial, font=font)
            if (bbox[2] - bbox[0]) <= max_w or not cur:
                cur.append(w)
            else:
                lines.append(" ".join(cur))
                cur = [w]
        if cur:
            lines.append(" ".join(cur))
        widest = max((draw.textbbox((0, 0), ln, font=font)[2] - draw.textbbox((0, 0), ln, font=font)[0]) for ln in lines)
        if len(lines) <= 2 and widest <= max_w:
            return lines, font
    font = _load_font(32)
    mid = max(1, len(words) // 2)
    return [" ".join(words[:mid]), " ".join(words[mid:])] if len(words) > 1 else words, font


def _build_glow_canvas(
    width: int,
    height: int,
    accent: tuple[int, int, int],
    backdrop_src: Image.Image | None = None,
) -> Image.Image:
    """Builds a rich radial-spotlight background canvas instead of plain flat/black bars."""
    if backdrop_src is not None:
        bg = _crop_to_target(backdrop_src.copy(), width, height)
        bg = bg.filter(ImageFilter.GaussianBlur(radius=28))
        bg = ImageEnhance.Brightness(bg).enhance(0.32)
        bg = ImageEnhance.Color(bg).enhance(1.35)
        canvas = bg.convert("RGBA")
    else:
        canvas = Image.new("RGBA", (width, height), (9, 13, 22, 255))

    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx, cy = width // 2, int(height * 0.56)
    max_r = int(max(width, height) * 0.62)
    for step in range(18, 0, -1):
        frac = step / 18.0
        r = int(max_r * frac)
        alpha = int((1.0 - frac) * 105)
        gd.ellipse([(cx - r, cy - r), (cx + r, cy + r)], fill=(*accent, alpha))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=24))
    canvas = Image.alpha_composite(canvas, glow)

    # Subtle diagonal speed lines / graphic energy
    lines_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lines_layer)
    for angle_offset in range(-height, width + height, 90):
        ld.line([(angle_offset, height), (angle_offset + height // 2, 0)], fill=(*accent, 18), width=2)
    return Image.alpha_composite(canvas, lines_layer)


def _draw_card(canvas: Image.Image, frame_img: Image.Image, box: tuple[int, int, int, int], accent: tuple[int, int, int], radius: int = 18) -> Image.Image:
    x0, y0, x1, y1 = box
    cw, ch = max(1, x1 - x0), max(1, y1 - y0)
    card = _crop_to_target(frame_img, cw, ch)
    card = ImageEnhance.Contrast(card).enhance(1.16)
    card = ImageEnhance.Color(card).enhance(1.18)

    mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(mask).rounded_rectangle([(0, 0), (cw - 1, ch - 1)], radius=radius, fill=255)

    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle([(x0 - 3, y0 - 3), (x1 + 3, y1 + 3)], radius=radius + 3, fill=(*accent, 145))
    sd.rounded_rectangle([(x0 + 6, y0 + 10), (x1 + 6, y1 + 10)], radius=radius, fill=(0, 0, 0, 165))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=8))
    out = Image.alpha_composite(canvas, shadow)
    out.paste(card.convert("RGBA"), (x0, y0), mask)

    border = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle([(x0, y0), (x1, y1)], radius=radius, outline=(*accent, 235), width=4)
    return Image.alpha_composite(out, border)


def _draw_vertical_gradient(overlay: Image.Image, y_start: int, y_end: int, top_alpha: int, bottom_alpha: int) -> None:
    draw = ImageDraw.Draw(overlay)
    w, _ = overlay.size
    span = max(1, y_end - y_start)
    for y in range(y_start, y_end):
        t = (y - y_start) / span
        alpha = int(top_alpha + (bottom_alpha - top_alpha) * t)
        draw.line([(0, y), (w, y)], fill=(8, 12, 20, alpha))


def _render_graphic_emblem(canvas: Image.Image, accent: tuple[int, int, int], video_type: str) -> Image.Image:
    """Adds procedural geometric focal rings for pure graphic/typographic mode."""
    w, h = canvas.size
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    cx = w // 2
    cy = int(h * 0.62) if video_type == "short" else int(h * 0.48)
    for r, alpha, width in ((220, 190, 5), (165, 115, 3), (110, 70, 2)):
        d.ellipse([(cx - r, cy - r), (cx + r, cy + r)], outline=(*accent, alpha), width=width)
    for deg in range(0, 360, 30):
        rad = math.radians(deg)
        x_in, y_in = cx + int(math.cos(rad) * 130), cy + int(math.sin(rad) * 130)
        x_out, y_out = cx + int(math.cos(rad) * 245), cy + int(math.sin(rad) * 245)
        d.line([(x_in, y_in), (x_out, y_out)], fill=(*accent, 90), width=3)
    return Image.alpha_composite(canvas, layer)


def generate_thumbnail(
    video_id: str,
    version: int,
    candidate_frames: list[str],
    headline: str,
    thumb_dir: Path,
    *,
    video_type: str = "long",
    custom_thumbnail_path: str | Path | None = None,
    thumbnail_style: str = "auto",
    thumbnail_prompt: str = "",
    thumbnail_badge: str = "",
    thumbnail_accent: str = "",
    overlay_text: bool = True,
    cloudflare_account_id: str = "",
    cloudflare_api_token: str = "",
    hf_token: str = "",
) -> Path:
    """Generates a format-aware (720x1280 short / 1280x720 long) graphic or frame thumbnail."""
    thumb_dir.mkdir(parents=True, exist_ok=True)
    target_w, target_h = target_size_for_type(video_type)
    out_path = thumb_dir / f"{video_id}_v{version}.jpg"

    chosen_badge = (thumbnail_badge or ("SHORTS" if video_type == "short" else "WATCH NOW")).upper()[:18]
    chosen_accent = _parse_hex_color(thumbnail_accent, (16, 185, 129) if video_type == "short" else (250, 204, 21))
    chosen_headline = (headline or "MUST WATCH!").strip()[:36]
    style = (thumbnail_style or "auto").strip().lower()

    custom_src = Path(custom_thumbnail_path) if custom_thumbnail_path else None
    ai_source: Path | None = custom_src if (custom_src and custom_src.exists()) else None

    if ai_source is None and thumbnail_prompt.strip() and ((cloudflare_account_id and cloudflare_api_token) or hf_token):
        raw_ai_path = thumb_dir / f".ai_raw_{video_id}_v{version}.png"
        ai_source = generate_ai_background(
            thumbnail_prompt,
            target_w,
            target_h,
            raw_ai_path,
            cloudflare_account_id=cloudflare_account_id,
            cloudflare_api_token=cloudflare_api_token,
            hf_token=hf_token,
            variant=version,
        )

    if version > 1:
        alt_pool = [h for h in _REGEN_ACCENTS if _parse_hex_color(h, chosen_accent) != chosen_accent] or list(_REGEN_ACCENTS)
        chosen_accent = _parse_hex_color(alt_pool[(version - 2) % len(alt_pool)], chosen_accent)

    if ai_source is not None:
        with Image.open(ai_source) as src:
            crop_focus = ("center", "upper", "lower")[max(0, version - 1) % 3]
            img = _crop_to_target(src.convert("RGB"), target_w, target_h, focus=crop_focus)
            img = ImageEnhance.Contrast(img).enhance(1.10)
            img = ImageEnhance.Color(img).enhance(1.10)
        canvas = img.convert("RGBA")
        resolved_style = "ai_art"
    else:
        frame_paths = [Path(p) for p in candidate_frames]
        best_path = select_frame_for_variant(frame_paths, variant=version)
        with Image.open(best_path) as b_im:
            best_raw = b_im.convert("RGB")
        best_clean, heavy_letterbox = extract_active_content(best_raw)

        if style == "auto":
            if version > 1:
                resolved_style = STYLE_ROTATION[(version - 1) % len(STYLE_ROTATION)]
                if resolved_style == "graphic_typographic" and len([p for p in frame_paths if p.exists()]) >= 2:
                    # Prefer distinct video shots over plain emblem rings when candidate frames exist
                    resolved_style = ("poster_card", "multi_frame", "clean_hero")[(version - 2) % 3]
                if heavy_letterbox and resolved_style == "clean_hero":
                    resolved_style = "poster_card"
            elif video_type == "short" and heavy_letterbox:
                resolved_style = "multi_frame" if len(frame_paths) >= 2 else "poster_card"
            elif heavy_letterbox:
                resolved_style = "poster_card"
            else:
                resolved_style = "clean_hero"
        else:
            resolved_style = style

        if resolved_style == "graphic_typographic":
            canvas = _build_glow_canvas(target_w, target_h, chosen_accent, backdrop_src=best_clean)
            canvas = _render_graphic_emblem(canvas, chosen_accent, video_type)
        elif resolved_style == "multi_frame":
            diverse = select_diverse_frames(frame_paths, limit=3, variant=version)
            cleaned: list[Image.Image] = []
            for dp in diverse:
                with Image.open(dp) as dim:
                    c_im, _ = extract_active_content(dim.convert("RGB"))
                    cleaned.append(c_im)
            canvas = _build_glow_canvas(target_w, target_h, chosen_accent, backdrop_src=cleaned[0])
            if video_type == "short":
                top_y = 330
                gap = 22
                card_w = target_w - 84
                card_h = max(180, (target_h - top_y - 160 - gap * (len(cleaned) - 1)) // max(1, len(cleaned)))
                for idx, cim in enumerate(cleaned):
                    cy0 = top_y + idx * (card_h + gap)
                    canvas = _draw_card(canvas, cim, (42, cy0, 42 + card_w, cy0 + card_h), chosen_accent, radius=20)
            else:
                # Long-form horizontal multi-panel right-weighted or crisp 3-panel showcase
                gap = 18
                card_w = (target_w - 112 - gap * (len(cleaned) - 1)) // max(1, len(cleaned))
                card_h = 300
                cy0 = 64
                for idx, cim in enumerate(cleaned):
                    cx0 = 56 + idx * (card_w + gap)
                    canvas = _draw_card(canvas, cim, (cx0, cy0, cx0 + card_w, cy0 + card_h), chosen_accent, radius=16)
        elif resolved_style == "poster_card":
            canvas = _build_glow_canvas(target_w, target_h, chosen_accent, backdrop_src=best_clean)
            if video_type == "short":
                card_w = target_w - 80
                natural_h = int(card_w * (best_clean.height / max(1, best_clean.width)))
                card_h = max(340, min(580, natural_h))
                avail_top = 340
                avail_h = target_h - avail_top - 180
                y0 = avail_top + max(0, (avail_h - card_h) // 2)
                canvas = _draw_card(canvas, best_clean, (40, y0, 40 + card_w, y0 + card_h), chosen_accent, radius=24)
            else:
                canvas = _draw_card(canvas, best_clean, (520, 56, target_w - 56, target_h - 56), chosen_accent, radius=22)
        else:  # clean_hero
            graded = ImageEnhance.Contrast(best_clean).enhance(1.16)
            graded = ImageEnhance.Color(graded).enhance(1.18)
            crop_focus = ("center", "upper", "lower")[max(0, version - 1) % 3]
            canvas = _crop_to_target(graded, target_w, target_h, focus=crop_focus).convert("RGBA")

    if overlay_text:
        scrim = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
        if video_type == "short":
            _draw_vertical_gradient(scrim, 0, int(target_h * 0.31), 220, 0)
        elif resolved_style == "poster_card":
            # Left-side gradient scrim for long-form poster_card layout
            draw_scrim = ImageDraw.Draw(scrim)
            for x in range(0, 560):
                alpha = int(225 * (1.0 - x / 560.0))
                draw_scrim.line([(x, 0), (x, target_h)], fill=(8, 12, 20, alpha))
        else:
            _draw_vertical_gradient(scrim, int(target_h * 0.45), target_h, 0, 220)
        img = Image.alpha_composite(canvas, scrim).convert("RGB")

        draw = ImageDraw.Draw(img, "RGBA")
        if resolved_style == "graphic_typographic":
            pad_x = 56 if video_type == "short" else 90
            max_text_w = target_w - pad_x * 2
            lines, font = _wrap_headline(draw, chosen_headline, max_text_w, 86 if video_type == "short" else 92)
            badge_font = _load_font(30)
            badge_bb = draw.textbbox((0, 0), chosen_badge, font=badge_font)
            bw, bh = badge_bb[2] - badge_bb[0] + 34, badge_bb[3] - badge_bb[1] + 16
            lhs = [draw.textbbox((0, 0), ln, font=font)[3] - draw.textbbox((0, 0), ln, font=font)[1] for ln in lines]
            block_h = bh + 28 + sum(lhs) + max(0, (len(lines) - 1) * 14)
            badge_y = (int(target_h * 0.44) - block_h // 2) if video_type == "short" else ((target_h - block_h) // 2)
            bx = (target_w - bw) // 2
            y_cursor = badge_y + bh + 28
        elif video_type == "short":
            pad_x = 42
            max_text_w = target_w - pad_x * 2
            lines, font = _wrap_headline(draw, chosen_headline, max_text_w, 64)
            badge_font = _load_font(26)
            badge_bb = draw.textbbox((0, 0), chosen_badge, font=badge_font)
            bw, bh = badge_bb[2] - badge_bb[0] + 28, badge_bb[3] - badge_bb[1] + 14
            badge_y = 54
            bx = (target_w - bw) // 2
            y_cursor = badge_y + bh + 18
        elif resolved_style == "poster_card":
            pad_x = 56
            max_text_w = 430
            lines, font = _wrap_headline(draw, chosen_headline, max_text_w, 72)
            badge_font = _load_font(28)
            badge_bb = draw.textbbox((0, 0), chosen_badge, font=badge_font)
            bw, bh = badge_bb[2] - badge_bb[0] + 28, badge_bb[3] - badge_bb[1] + 14
            badge_y = 190
            bx = pad_x
            y_cursor = badge_y + bh + 22
        else:
            pad_x = 56
            max_text_w = target_w - pad_x * 2
            lines, font = _wrap_headline(draw, chosen_headline, max_text_w, 76)
            badge_font = _load_font(28)
            badge_bb = draw.textbbox((0, 0), chosen_badge, font=badge_font)
            bw, bh = badge_bb[2] - badge_bb[0] + 28, badge_bb[3] - badge_bb[1] + 14
            line_heights = [draw.textbbox((0, 0), ln, font=font)[3] - draw.textbbox((0, 0), ln, font=font)[1] for ln in lines]
            total_text_h = sum(line_heights) + max(0, (len(lines) - 1) * 10)
            badge_y = target_h - total_text_h - bh - 76
            bx = pad_x
            y_cursor = badge_y + bh + 16
            draw.rectangle([(pad_x - 16, badge_y), (pad_x - 8, target_h - 44)], fill=(*chosen_accent, 255))

        draw.rounded_rectangle([(bx, badge_y), (bx + bw, badge_y + bh)], radius=8, fill=(*chosen_accent, 245))
        badge_fg = _contrast_text_on_accent(chosen_accent)
        draw.text((bx + 14, badge_y + 5), chosen_badge, font=badge_font, fill=(*badge_fg, 255))

        for ln in lines:
            bb = draw.textbbox((0, 0), ln, font=font)
            lw, lh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (target_w - lw) // 2 if (video_type == "short" or resolved_style == "graphic_typographic") else pad_x
            draw.text((tx + 3, y_cursor + 4), ln, font=font, fill=(0, 0, 0, 215))
            draw.text(
                (tx, y_cursor),
                ln,
                font=font,
                fill=(255, 255, 255, 255),
                stroke_width=5,
                stroke_fill=(0, 0, 0, 255),
            )
            y_cursor += lh + 10
    else:
        img = canvas.convert("RGB")

    for quality in (92, 86, 80):
        img.save(out_path, format="JPEG", quality=quality, optimize=True)
        if out_path.stat().st_size <= 2 * 1024 * 1024:
            break

    validate_thumbnail(out_path, video_type=video_type)
    return out_path
