"""Configuration loader for the local AO3 Archive & Marked-for-Later Sync."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


_PLACEHOLDERS = {"your_ao3_username", "your_ao3_password"}


def _load_dotenv(dotenv_path: Path) -> None:
    """Load simple KEY=VALUE lines from .env without requiring python-dotenv."""
    if not dotenv_path.is_file():
        return
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value in _PLACEHOLDERS:
            continue
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")
_load_dotenv(BASE_DIR / ".env.example")


# ============================================================================
# QUICK HARDCODE OPTION (or set via .env / environment variables / Web UI)
# Since this runs privately in your Alpine LXC container, you can either edit
# HARDCODED_AO3_USERNAME / HARDCODED_AO3_PASSWORD directly below or use .env.
# ============================================================================
HARDCODED_AO3_USERNAME = ""
HARDCODED_AO3_PASSWORD = ""


@dataclass
class Config:
    host: str
    port: int
    data_dir: Path
    db_path: Path
    cookie_path: Path
    ao3_base_url: str
    ao3_username: str
    ao3_password: str
    ao3_session_cookie: str
    sync_interval_minutes: int
    catchup_interval_seconds: int
    max_downloads_per_sync: int
    wip_check_cooldown_hours: int
    sync_on_startup: bool
    check_wips_on_sync: bool
    request_delay_seconds: float
    secret_key: str

    @classmethod
    def from_env(cls, data_dir: Path | None = None) -> "Config":
        resolved_data_dir = data_dir or Path(
            os.environ.get("AO3_DATA_DIR", str(BASE_DIR / "data"))
        )
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
        return cls(
            host=os.environ.get("AO3_HOST", "0.0.0.0"),
            port=int(os.environ.get("AO3_PORT", "8000")),
            data_dir=resolved_data_dir,
            db_path=Path(
                os.environ.get("AO3_DB_PATH", str(resolved_data_dir / "archive.sqlite3"))
            ),
            cookie_path=Path(
                os.environ.get(
                    "AO3_COOKIE_PATH", str(resolved_data_dir / "ao3_cookies.json")
                )
            ),
            ao3_base_url=os.environ.get(
                "AO3_BASE_URL", "https://archiveofourown.org"
            ).rstrip("/"),
            ao3_username=os.environ.get("AO3_USERNAME", HARDCODED_AO3_USERNAME).strip(),
            ao3_password=os.environ.get("AO3_PASSWORD", HARDCODED_AO3_PASSWORD),
            ao3_session_cookie=os.environ.get("AO3_SESSION_COOKIE", "").strip(),
            sync_interval_minutes=int(
                os.environ.get("AO3_SYNC_INTERVAL_MINUTES", "30")
            ),
            catchup_interval_seconds=int(
                os.environ.get("AO3_CATCHUP_INTERVAL_SECONDS", "180")
            ),
            max_downloads_per_sync=int(
                os.environ.get("AO3_MAX_DOWNLOADS_PER_SYNC", "1")
            ),
            wip_check_cooldown_hours=int(
                os.environ.get("AO3_WIP_CHECK_COOLDOWN_HOURS", "12")
            ),
            sync_on_startup=os.environ.get("AO3_SYNC_ON_STARTUP", "true").lower()
            in ("1", "true", "yes", "on"),
            check_wips_on_sync=os.environ.get("AO3_CHECK_WIPS", "true").lower()
            in ("1", "true", "yes", "on"),
            request_delay_seconds=float(
                os.environ.get("AO3_REQUEST_DELAY_SECONDS", "6.0")
            ),
            secret_key=os.environ.get("AO3_SECRET_KEY", "local-ao3-archive-secret"),
        )
