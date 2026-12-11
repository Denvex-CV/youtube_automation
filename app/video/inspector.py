from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.video.classifier import classify_video


def inspect_video(video_path: Path, probe: dict[str, Any], cfg: AppConfig, work_dir: Path) -> dict[str, Any]:
    """Runs multi-shot timeline inspection via video-use (or ffmpeg fallback) + classification."""
    work_dir.mkdir(parents=True, exist_ok=True)
    duration = float(probe["duration"])
    cls = classify_video(duration, int(probe["width"]), int(probe["height"]))

    filmstrip_path = work_dir / "timeline.png"
    used_video_use = False
    timeline_script = cfg.video_use_dir / "helpers" / "timeline_view.py"

    if timeline_script.exists():
        res = subprocess.run(
            [sys.executable, str(timeline_script), str(video_path), "0", f"{duration:.2f}", "-o", str(filmstrip_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode == 0 and filmstrip_path.exists():
            used_video_use = True

    if not used_video_use:
        # Explicit FFmpeg multi-shot fallback across beginning, middle, and end
        fps_expr = f"fps=6/{max(duration, 1.0):.2f}"
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(video_path),
                "-vf", f"{fps_expr},scale=320:-1,tile=3x2",
                "-frames:v", "1", "-q:v", "3", str(filmstrip_path),
            ],
            capture_output=True,
            timeout=60,
        )

    # Extract 6 individual candidate frames for thumbnail scoring
    frames_dir = work_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    sample_times = [round(duration * frac, 2) for frac in (0.08, 0.22, 0.40, 0.58, 0.75, 0.90)]
    frame_paths: list[str] = []
    for idx, ts in enumerate(sample_times):
        out_f = frames_dir / f"frame_{idx}.jpg"
        r = subprocess.run(
            ["ffmpeg", "-y", "-ss", str(ts), "-i", str(video_path), "-frames:v", "1", "-q:v", "2", str(out_f)],
            capture_output=True,
            timeout=30,
        )
        if r.returncode == 0 and out_f.exists():
            frame_paths.append(str(out_f))

    transcript_text = ""
    transcription_status = "unavailable (ELEVENLABS_API_KEY not configured)"
    transcribe_script = cfg.video_use_dir / "helpers" / "transcribe.py"
    if cfg.elevenlabs_api_key and transcribe_script.exists() and probe.get("has_audio"):
        tr = subprocess.run(
            [sys.executable, str(transcribe_script), str(video_path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if tr.returncode == 0:
            transcript_text = tr.stdout.strip()
            transcription_status = "completed"
        else:
            transcription_status = f"failed: {tr.stderr.strip()[:120]}"

    return {
        "video_type": cls.video_type,
        "classification_confidence": cls.confidence,
        "classification_reason": cls.reason,
        "duration": duration,
        "filmstrip_path": str(filmstrip_path) if filmstrip_path.exists() else None,
        "candidate_frames": frame_paths,
        "used_video_use": used_video_use,
        "transcription_status": transcription_status,
        "transcript": transcript_text,
        "analysis_complete": bool(used_video_use and transcription_status == "completed"),
    }
