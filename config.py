"""Settings from environment variables, with `.env` (next to this file) filling in anything not already set."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


DOTENV = Path(__file__).with_name(".env")


def load_dotenv(path: Path | None = DOTENV) -> None:
    """Minimal KEY=VALUE reader. Real environment variables win; empty values are ignored."""
    if path is None:
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value:
            os.environ.setdefault(key, value)


def _int_set(raw: str) -> frozenset[int]:
    try:
        return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)
    except ValueError:
        raise SystemExit("ALLOWED_USERS must be numeric Telegram ids separated by commas, or * for everyone") from None


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_users: frozenset[int]
    open_access: bool = False
    stashd_url: str = "http://localhost:8000"
    stashd_password: str = ""
    public_url: str = ""
    auto_download: bool = False
    default_video_quality: str = "highest"
    default_audio_quality: str = "mp3"
    upload_timeout: int = 600
    upload_limit_mb: int = 50   # Telegram cloud Bot API limit
    poll_seconds: float = 3.0
    edit_seconds: float = 3.0
    cooldown_seconds: float = 2.0 # minimum gap between link submissions per user
    max_wait_seconds: int = 4 * 3600
    admin_users: frozenset = frozenset()   # may cancel, retry and see everyone's downloads when ALLOWED_USERS=*
    state_file: str = ""                   # where watched downloads are remembered across restarts ("" = off)
    max_active_per_user: int = 0           # 0 = no limit; with ALLOWED_USERS=* it defaults to 3

    @classmethod
    def from_env(cls, dotenv: Path | None = DOTENV) -> "Config":
        load_dotenv(dotenv)
        token = os.environ.get("BOT_TOKEN", "").strip()
        raw_users = os.environ.get("ALLOWED_USERS", "").strip()
        open_access = raw_users == "*"
        users = frozenset() if open_access else _int_set(raw_users)
        if not token:
            raise SystemExit("BOT_TOKEN is not set: put it in .env or the environment")
        if not users and not open_access:
            raise SystemExit("ALLOWED_USERS is empty: set your Telegram user id in .env (ask @userinfobot), or * to allow everyone")
        admin_raw = os.environ.get("ADMIN_USERS", "").strip()
        try:
            admins = frozenset(int(x) for x in admin_raw.replace(" ", "").split(",") if x)
        except ValueError:
            raise SystemExit("ADMIN_USERS must be numeric Telegram ids separated by commas") from None
        max_active = int(os.environ.get("MAX_ACTIVE_PER_USER", "3" if open_access else "0"))
        return cls(
            bot_token=token,
            allowed_users=users,
            open_access=open_access,
            stashd_url=os.environ.get("STASHD_URL", "http://localhost:8000").rstrip("/"),
            stashd_password=os.environ.get("STASHD_PASSWORD", ""),
            public_url=os.environ.get("STASHD_PUBLIC_URL", "").rstrip("/"),
            auto_download=os.environ.get("AUTO_DOWNLOAD", "0").strip().lower() not in ("0", "false", "no", "off"),
            default_video_quality=os.environ.get("DEFAULT_VIDEO_QUALITY", "highest"),
            default_audio_quality=os.environ.get("DEFAULT_AUDIO_QUALITY", "mp3"),
            upload_timeout=int(os.environ.get("UPLOAD_TIMEOUT", "600")),
            upload_limit_mb=int(os.environ.get("UPLOAD_LIMIT_MB", "50")),
            poll_seconds=float(os.environ.get("POLL_SECONDS", "3")),
            edit_seconds=float(os.environ.get("EDIT_SECONDS", "3")),
            cooldown_seconds=float(os.environ.get("COOLDOWN_SECONDS", "2")),
            admin_users=admins,
            max_active_per_user=max_active,
            state_file=os.environ.get("STATE_FILE", str(Path(__file__).with_name("state.json"))),
        )
