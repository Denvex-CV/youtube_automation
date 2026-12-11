from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

SUPPORTED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}


@dataclass(frozen=True)
class ProbeInfo:
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    codec_name: str
    file_size: int


def is_safe_child_path(base_dir: Path, target_path: Path) -> bool:
    try:
        target_path.resolve().relative_to(base_dir.resolve())
        return True
    except ValueError:
        return False


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def wait_for_file_stability(path: Path, stability_seconds: float = 5.0, poll_interval: float = 1.0) -> bool:
    if not path.exists():
        return False
    prev_size = -1
    prev_mtime = -1
    stable_since = None
    deadline = time.monotonic() + max(stability_seconds * 4, 15.0)
    while time.monotonic() < deadline:
        if not path.exists():
            return False
        try:
            st = path.stat()
            with path.open("rb"):
                pass
        except OSError:
            stable_since = None
            time.sleep(poll_interval)
            continue

        if st.st_size > 0 and st.st_size == prev_size and st.st_mtime_ns == prev_mtime:
            if stable_since is None:
                stable_since = time.monotonic()
            if time.monotonic() - stable_since >= stability_seconds:
                return True
        else:
            prev_size = st.st_size
            prev_mtime = st.st_mtime_ns
            stable_since = time.monotonic() if st.st_size > 0 else None
        time.sleep(poll_interval)
    return False


def probe_video(path: Path) -> ProbeInfo:
    if not path.exists():
        raise FileNotFoundError(f"Video file missing: {path}")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_format",
        "-show_streams",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise ValueError(f"ffprobe failed: {res.stderr.strip()}")
    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    v_streams = [s for s in streams if s.get("codec_type") == "video"]
    if not v_streams:
        raise ValueError("No video stream found")
    vs = v_streams[0]
    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    fmt = data.get("format", {})
    duration = float(fmt.get("duration") or vs.get("duration") or 0.0)
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    if duration <= 0 or width <= 0 or height <= 0:
        raise ValueError(f"Invalid video dimensions/duration: {width}x{height} {duration}s")

    fps_raw = vs.get("r_frame_rate") or "30/1"
    if "/" in fps_raw:
        num, den = fps_raw.split("/", 1)
        fps = float(num) / max(1.0, float(den))
    else:
        fps = float(fps_raw)

    return ProbeInfo(
        duration=duration,
        width=width,
        height=height,
        fps=round(fps, 2),
        has_audio=len(a_streams) > 0,
        codec_name=str(vs.get("codec_name") or "unknown"),
        file_size=path.stat().st_size,
    )
