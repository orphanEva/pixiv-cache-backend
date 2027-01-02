"""Internal compatibility settings for standalone transport/storage tests.

Production always injects V10Settings.adapter_settings(); this module does
not read the old .env file or expose removed V9 service configuration.
"""
from functools import lru_cache
from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    storage_root: Path = Path("./data/pixiv")
    pixiv_refresh_token: str = ""
    pixiv_cookie: str = ""
    pixiv_primary_user_id: str = ""
    pixiv_request_interval_seconds: float = Field(default=2.0, ge=0)
    pixiv_rate_limit_cooldown_seconds: float = Field(default=300, ge=1)
    pixiv_global_request_interval_seconds: float | None = Field(default=None, gt=0)
    pixiv_auth_failure_cooldown_seconds: float = Field(default=300, ge=1)
    pixiv_rate_limit_prefix: str = "pixiv:rate"
    series_max_pages: int = 100
    series_max_works: int = 2000
    pixiv_web_user_agent: str = "Mozilla/5.0"
    pixiv_web_accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    pixiv_image_resume_enabled: bool = False
    pixiv_image_resume_ttl_seconds: int = Field(default=86400, ge=60)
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

    model_config = SettingsConfigDict(extra="ignore")


@lru_cache
def get_settings() -> Settings:
    return Settings()
