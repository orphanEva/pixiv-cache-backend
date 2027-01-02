"""Internal compatibility settings for standalone transport/storage tests.

Production always injects V10Settings.adapter_settings(); this module does
not read the old .env file or expose removed V9 service configuration.
"""
from functools import lru_cache
from pathlib import Path
from typing import Literal
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    redis_url: str = "redis://localhost:6379/0"
    storage_root: Path = Path("./data/pixiv")
    pixiv_refresh_token: str = ""
    pixiv_cookie: str = ""
    pixiv_account_count: int = Field(default=0, ge=0, le=8)
    pixiv_primary_user_id: str = ""
    pixiv_request_interval_seconds: float = Field(default=2.0, ge=0)
    pixiv_rate_limit_cooldown_seconds: float = Field(default=300, ge=1)
    pixiv_global_request_interval_seconds: float | None = Field(default=None, gt=0)
    pixiv_auth_failure_cooldown_seconds: float = Field(default=300, ge=1)
    pixiv_rate_limit_prefix: str = "pixiv:rate"
    pixiv_auto_bookmark_restrict: Literal["private", "public"] = "private"
    series_max_pages: int = 100
    series_max_works: int = 2000
    pixiv_web_user_agent: str = "Mozilla/5.0"
    pixiv_web_accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    remote_check_ttl_seconds: int = 21600
    pixiv_image_resume_enabled: bool = False
    pixiv_image_resume_ttl_seconds: int = Field(default=86400, ge=60)
    cache_lock_prefix: str = "pixiv-cache:"
    max_asset_bytes: int = 150 * 1024 * 1024
    storage_min_free_bytes: int = 2 * 1024 * 1024 * 1024
    download_timeout_seconds: int = 120
    ugoira_generate_mp4: bool = True
    ugoira_keep_extracted_frames: bool = False
    ugoira_prefer_original: bool = True
    ugoira_max_frames: int = 10000
    ugoira_max_uncompressed_bytes: int = 2 * 1024 * 1024 * 1024
    ffmpeg_binary: str = "ffmpeg"
    ugoira_conversion_timeout_seconds: int = Field(default=600, ge=1)
    maintenance_freeze_key: str = "pixiv:maintenance:freeze"
    maintenance_freeze_ttl_seconds: int = 2 * 3600
    maintenance_freeze_wait_seconds: int = 5
    maintenance_wait_for_writers_seconds: int = 30 * 60
    maintenance_writer_ttl_seconds: int = Field(default=180, ge=3)

    model_config = SettingsConfigDict(extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
