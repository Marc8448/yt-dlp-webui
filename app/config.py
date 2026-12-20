"""Runtime settings, read from environment variables."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, default)))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, default)))
    except ValueError:
        return default


@dataclass
class Settings:
    download_dir: Path = Path("/downloads")
    config_dir: Path = Path("/config")
    max_concurrent: int = 2
    history_limit: int = 200
    cookies_file: Path | None = None
    sub_langs: str = "en.*,de.*"
    extra_args: list[str] = field(default_factory=list)
    auth_mode: str = ""  # "", "none", "password" or "proxy" ("" = password if credentials are set)
    auth_username: str = ""
    auth_password: str = ""
    session_secret: str = ""
    session_days: int = 30
    proxy_user_header: str = "X-authentik-username"
    logout_url: str = ""
    retention_minutes: int = 30  # 0 = keep files forever
    max_storage_gb: float = 10.0  # 0 = no limit

    @property
    def temp_dir(self) -> Path:
        # Partial downloads live here so they never show up in the file list.
        return self.download_dir / ".incomplete"

    @property
    def jobs_file(self) -> Path:
        return self.config_dir / "jobs.json"

    @property
    def max_storage_bytes(self) -> int:
        return int(self.max_storage_gb * 1024**3)

    @property
    def mode(self) -> str:
        """Effective auth mode: none, password or proxy."""
        mode = self.auth_mode.strip().lower()
        if mode in {"none", "password", "proxy"}:
            return mode
        return "password" if self.auth_username and self.auth_password else "none"

    @property
    def auth_enabled(self) -> bool:
        return self.mode == "password"

    @property
    def effective_logout_url(self) -> str:
        if self.logout_url:
            return self.logout_url
        # Authentik forward auth (single application) signs out here.
        return "/outpost.goauthentik.io/sign_out" if self.mode == "proxy" else ""

    def validate(self) -> None:
        if self.auth_mode.strip() and self.auth_mode.strip().lower() not in {"none", "password", "proxy"}:
            raise ValueError(f"AUTH_MODE must be none, password or proxy (got '{self.auth_mode}')")
        if self.mode == "password" and not (self.auth_username and self.auth_password):
            raise ValueError("AUTH_MODE=password needs AUTH_USERNAME and AUTH_PASSWORD")

    @classmethod
    def from_env(cls) -> Settings:
        config_dir = Path(os.getenv("CONFIG_DIR", "/config"))
        cookies = os.getenv("COOKIES_FILE", str(config_dir / "cookies.txt"))
        return cls(
            download_dir=Path(os.getenv("DOWNLOAD_DIR", "/downloads")),
            config_dir=config_dir,
            max_concurrent=_int("MAX_CONCURRENT_DOWNLOADS", 2),
            history_limit=_int("HISTORY_LIMIT", 200),
            cookies_file=Path(cookies) if cookies else None,
            sub_langs=os.getenv("SUB_LANGS", "en.*,de.*"),
            extra_args=shlex.split(os.getenv("YTDLP_EXTRA_ARGS", "")),
            auth_mode=os.getenv("AUTH_MODE", ""),
            auth_username=os.getenv("AUTH_USERNAME", ""),
            auth_password=os.getenv("AUTH_PASSWORD", ""),
            session_secret=os.getenv("SESSION_SECRET", ""),
            session_days=_int("SESSION_DAYS", 30),
            proxy_user_header=os.getenv("PROXY_USER_HEADER", "X-authentik-username"),
            logout_url=os.getenv("LOGOUT_URL", ""),
            retention_minutes=_int("FILE_RETENTION_MINUTES", 30, minimum=0),
            max_storage_gb=_float("MAX_STORAGE_GB", 10.0),
        )


def env_flag(name: str, default: bool = False) -> bool:
    return _bool(name, default)
