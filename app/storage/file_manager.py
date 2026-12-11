from __future__ import annotations

import shutil
from pathlib import Path

from app.scanner.validator import is_safe_child_path


def safe_move_file(src: Path, dest_dir: Path, filename: str | None = None) -> Path:
    """Safely moves src to dest_dir without deleting src until destination is verified."""
    if not src.exists():
        raise FileNotFoundError(f"Source file missing: {src}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target_name = filename or src.name
    dst = (dest_dir / target_name).resolve()
    if not is_safe_child_path(dest_dir, dst):
        raise ValueError(f"Unsafe destination path: {dst}")

    if dst.exists():
        stem, suf = dst.stem, dst.suffix
        counter = 1
        while dst.exists():
            dst = dest_dir / f"{stem}_{counter}{suf}"
            counter += 1

    try:
        src.rename(dst)
        return dst
    except OSError:
        # Cross-volume or locked fallback: copy then verify size before unlinking src
        tmp = dst.with_suffix(dst.suffix + ".part")
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            tmp.unlink(missing_ok=True)
            raise IOError("Copied file size mismatch; keeping original intact")
        tmp.rename(dst)
        src.unlink()
        return dst
