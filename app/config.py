from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


@dataclass(frozen=True)
class AppConfig:
    root_dir: Path
    raw_dir: Path
    scheduled_dir: Path
    denied_dir: Path
    accepted_dir: Path
    thumb_dir: Path
    data_dir: Path
    logs_dir: Path
    db_path: Path
    timezone: str
    post_time: str
    stability_seconds: float
    telegram_bot_token: str
    telegram_chat_id: str
    yt_client_id: str
    yt_client_secret: str
    yt_token_file: Path
    made_for_kids: bool
    video_use_dir: Path
    hf_token: str = ""
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    telegram_idle_timeout_seconds: float = 1800.0

    def ensure_dirs(self) -> None:
        for d in (
            self.raw_dir,
            self.scheduled_dir,
            self.denied_dir,
            self.accepted_dir,
            self.thumb_dir,
            self.data_dir,
            self.logs_dir,
        ):
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise OSError(f"Cannot create or access directory '{d}': {exc}") from exc

    def validate(self, require_external: bool = False) -> list[str]:
        errors: list[str] = []
        folder_map = {
            "RAW_DIR": self.raw_dir,
            "THUMB_DIR": self.thumb_dir,
            "SCHEDULED_DIR": self.scheduled_dir,
            "DENIED_DIR": self.denied_dir,
            "ACCEPTED_DIR": self.accepted_dir,
        }
        seen_paths: dict[str, str] = {}
        for name, path in folder_map.items():
            if path.exists() and not path.is_dir():
                errors.append(f"{name} points to a file instead of a directory: {path}")
            norm = os.path.normcase(str(path.resolve()))
            if norm in seen_paths:
                errors.append(
                    f"Conflicting folder paths: {seen_paths[norm]} and {name} both resolve to {path}"
                )
            else:
                seen_paths[norm] = name

        if require_external:
            if not self.telegram_bot_token:
                errors.append("TELEGRAM_BOT_TOKEN is missing")
            if not self.telegram_chat_id:
                errors.append("TELEGRAM_CHAT_ID is missing")
            if not self.yt_client_id or not self.yt_client_secret:
                errors.append("YT_CLIENT_ID / YT_CLIENT_SECRET missing")
        if ":" not in self.post_time:
            errors.append(f"Invalid POST_TIME: {self.post_time}")
        return errors


def load_config(root_dir: Path | None = None) -> AppConfig:
    root = (root_dir or Path(__file__).resolve().parent.parent).resolve()
    load_dotenv_file(root / ".env")
    data_dir = root / "data"
    tok_raw = Path(os.environ.get("YT_TOKEN_FILE", "data/youtube-token.json"))
    yt_token_file = tok_raw if tok_raw.is_absolute() else (root / tok_raw).resolve()
    return AppConfig(
        root_dir=root,
        raw_dir=Path(os.environ.get("RAW_DIR") or (root / "RAW Videos")).resolve(),
        scheduled_dir=Path(os.environ.get("SCHEDULED_DIR") or (root / "Scheduled")).resolve(),
        denied_dir=Path(os.environ.get("DENIED_DIR") or (root / "Denied")).resolve(),
        accepted_dir=Path(os.environ.get("ACCEPTED_DIR") or (root / "Accepted")).resolve(),
        thumb_dir=Path(os.environ.get("THUMB_DIR") or (root / "thumbnails")).resolve(),
        data_dir=data_dir.resolve(),
        logs_dir=(root / "logs").resolve(),
        db_path=(data_dir / "automation.db").resolve(),
        timezone=os.environ.get("TIMEZONE", "Asia/Kolkata"),
        post_time=os.environ.get("POST_TIME", "21:00"),
        stability_seconds=float(os.environ.get("STABILITY_SECONDS", "5")),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
        yt_client_id=os.environ.get("YT_CLIENT_ID", ""),
        yt_client_secret=os.environ.get("YT_CLIENT_SECRET", ""),
        yt_token_file=yt_token_file,
        made_for_kids=os.environ.get("MADE_FOR_KIDS", "false").lower() == "true",
        video_use_dir=Path(os.environ.get("VIDEO_USE_DIR") or (root / "video-use")).resolve(),
        hf_token=os.environ.get("HF_TOKEN", "").strip(),
        cloudflare_account_id=os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        cloudflare_api_token=os.environ.get("CLOUDFLARE_API_TOKEN", "").strip(),
        telegram_idle_timeout_seconds=float(os.environ.get("TELEGRAM_IDLE_TIMEOUT_SECONDS", "1800")),
    )
