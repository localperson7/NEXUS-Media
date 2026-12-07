import os
from pathlib import Path
from typing import Optional
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "NEXUS Media API"
    app_version: str = "0.1.1-beta"
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)

    # Safety & resource limits (strict application-level bounds even if entrypoint is bypassed)
    max_file_size_bytes: int = Field(default=500 * 1024 * 1024, ge=1, le=2 * 1024 * 1024 * 1024)
    max_duration_seconds: int = Field(default=3600, ge=1, le=86400)
    max_concurrent_jobs: int = Field(default=3, ge=1, le=32)
    max_queued_jobs: int = Field(default=50, ge=0, le=500)
    job_ttl_seconds: int = Field(default=3600, ge=10, le=604800)
    rate_limit_per_minute: int = Field(default=45, ge=1, le=10000)
    auth_rate_limit_per_minute: int = Field(default=10, ge=1, le=1000)
    auth_global_rate_limit_per_minute: int = Field(default=15, ge=1, le=5000)
    unauth_rate_limit_per_minute: int = Field(default=30, ge=1, le=5000)
    unauth_global_rate_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    rate_limit_max_keys: int = Field(default=2048, ge=16, le=65536)
    subprocess_timeout_seconds: int = Field(default=300, ge=5, le=3600)
    max_total_storage_bytes: int = Field(default=0, ge=0, le=100 * 1024 * 1024 * 1024)

    # Cloud-test hardening toggles (all False locally so local production behavior is untouched)
    trust_proxy_headers: bool = False
    disable_api_docs: bool = False
    disable_video_transcoding: bool = False
    disable_network_ffprobe: bool = False
    enforce_ytdlp_egress_proxy: bool = False
    disable_ytdlp_generic_extractor: bool = False
    disable_dev_cors: bool = False
    cors_origins: str = ""

    # Storage & frontend paths
    storage_root: Path = Path(__file__).resolve().parent.parent / "tmp_jobs"
    database_path: Path = (
        Path(__file__).resolve().parent.parent / "storage" / "nexus_media.db"
    )
    frontend_dist_dir: Path = (
        Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
    )

    # Optional private access protection (recommended when exposing over Tailscale Serve)
    access_token: Optional[str] = None

    # Security flags (never enable allow_loopback in production)
    allow_loopback_for_tests: bool = False

    model_config = SettingsConfigDict(env_prefix="NEXUS_MEDIA_", extra="ignore")

    @model_validator(mode="after")
    def _validate_cross_field_bounds(self) -> "Settings":
        if self.max_total_storage_bytes > 0 and self.max_total_storage_bytes < self.max_file_size_bytes:
            raise ValueError(
                "max_total_storage_bytes must be 0 (unlimited) or >= max_file_size_bytes"
            )
        if self.auth_global_rate_limit_per_minute < self.auth_rate_limit_per_minute:
            raise ValueError(
                "auth_global_rate_limit_per_minute must be >= auth_rate_limit_per_minute"
            )
        if self.unauth_global_rate_limit_per_minute < self.unauth_rate_limit_per_minute:
            raise ValueError(
                "unauth_global_rate_limit_per_minute must be >= unauth_rate_limit_per_minute"
            )
        return self


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


settings = Settings()
ensure_private_dir(settings.storage_root)
ensure_private_dir(settings.database_path.parent)
