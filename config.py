"""Settings, read from environment variables (or a .env file loaded by the caller)."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _int_set(raw: str) -> frozenset[int]:
    return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_users: frozenset[int]
    stashd_url: str = "http://localhost:8000"
    stashd_password: str = ""
    public_url: str = ""          # how YOU reach Stashd from your phone (e.g. a Tailscale URL)
    auto_download: bool = True   # a plain link downloads straight away; False shows the format buttons
    default_video_quality: str = "1080p"  # used by /video when you give no quality
    default_audio_quality: str = "mp3"    # used by /audio
    upload_limit_mb: int = 50     # Telegram cloud Bot API limit; raise only with a local Bot API server
    poll_seconds: float = 3.0     # how often a running job is checked
    edit_seconds: float = 3.0     # minimum gap between edits of the status message
    cooldown_seconds: float = 2.0 # minimum gap between link submissions per user
    max_wait_seconds: int = 4 * 3600

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("BOT_TOKEN", "").strip()
        users = _int_set(os.environ.get("ALLOWED_USERS", ""))
        if not token:
            raise SystemExit("BOT_TOKEN is not set")
        if not users:
            # Without an allowlist anyone who finds the bot could use your server.
            raise SystemExit("ALLOWED_USERS is empty - refusing to start an open bot")
        return cls(
            bot_token=token,
            allowed_users=users,
            stashd_url=os.environ.get("STASHD_URL", "http://localhost:8000").rstrip("/"),
            stashd_password=os.environ.get("STASHD_PASSWORD", ""),
            public_url=os.environ.get("STASHD_PUBLIC_URL", "").rstrip("/"),
            auto_download=os.environ.get("AUTO_DOWNLOAD", "1").strip().lower() not in ("0", "false", "no", "off"),
            default_video_quality=os.environ.get("DEFAULT_VIDEO_QUALITY", "1080p"),
            default_audio_quality=os.environ.get("DEFAULT_AUDIO_QUALITY", "mp3"),
            upload_limit_mb=int(os.environ.get("UPLOAD_LIMIT_MB", "50")),
            poll_seconds=float(os.environ.get("POLL_SECONDS", "3")),
            edit_seconds=float(os.environ.get("EDIT_SECONDS", "3")),
            cooldown_seconds=float(os.environ.get("COOLDOWN_SECONDS", "2")),
        )
