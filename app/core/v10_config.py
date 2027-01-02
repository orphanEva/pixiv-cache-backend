"""Only V10_* settings are accepted. Legacy .env is never loaded."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
import re

from pydantic import BaseModel, Field, SecretStr, ConfigDict, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from app.core.v10_disk_policy import DiskAdmissionPolicy, GIB


class AuxiliaryAccount(BaseModel):
    model_config = ConfigDict(extra='forbid',hide_input_in_errors=True)
    user_id: str = Field(pattern=r'^[1-9][0-9]{0,31}$')
    refresh_token: SecretStr


class V10Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix='V10_', env_file='.env.v10',
                                      extra='forbid', hide_input_in_errors=True)
    database_url: SecretStr
    redis_url: SecretStr
    deployment_id: str = Field(pattern=r'^[a-zA-Z0-9_-]{16,128}$')
    api_key: SecretStr
    main_account_id: str = Field(pattern=r'^[1-9][0-9]{0,31}$')
    refresh_token: SecretStr
    cookie: SecretStr = SecretStr('')
    auxiliary_accounts: list[AuxiliaryAccount] = Field(default_factory=list,max_length=8)
    storage_root: Path = Path('/data/pixiv')
    mount_point: Path = Path('/data')
    enable_sync: bool = False
    enable_compression: bool = False
    reclaim_originals: bool = False
    enable_secondary_images: bool = False
    request_interval_seconds: float = Field(2, ge=1, le=60)
    global_request_interval_seconds: float | None = Field(None, ge=0, le=60)
    archive_workers: int = Field(2, ge=1, le=8)
    compression_workers: int = Field(4, ge=1, le=12)
    codec_threads: int = Field(2, ge=1, le=8)
    archive_capacity: int = Field(10000, ge=1, le=100000)
    archive_low_watermark: int | None = Field(None, ge=0, le=99999)
    compression_capacity: int = Field(3000, ge=1, le=100000)
    secondary_image_min_free_gib: int = Field(2048, gt=0)
    all_image_min_free_gib: int = Field(1024, gt=0)
    all_archive_min_free_gib: int = Field(500, gt=0)

    @model_validator(mode='after')
    def validate_isolation(self):
        try:
            db = make_url(self.database_url.get_secret_value())
            if (db.drivername != 'mysql+asyncmy' or not db.host or not db.username
                    or not db.database or not re.fullmatch(r'[A-Za-z0-9_]+_(?:v2|v10)',db.database)
                    or any(key!='charset' for key in db.query)
                    or db.query.get('charset','utf8mb4')!='utf8mb4'):
                raise ValueError
        except Exception:
            raise ValueError('Use an explicit MySQL asyncmy V10 database ending in _v2 or _v10') from None
        try:
            redis = urlsplit(self.redis_url.get_secret_value())
            # No duplicate db query overrides, unix URL or default DB 0.
            if (redis.scheme not in ('redis','rediss') or not redis.hostname
                    or not re.fullmatch(r'/[1-9][0-9]*',redis.path)
                    or redis.query or redis.fragment):
                raise ValueError
        except Exception:
            raise ValueError('Use a dedicated nonzero Redis database in the URL path') from None
        if self.deployment_id.startswith('REPLACE_'):
            raise ValueError('Set a unique deployment ID')
        if self.api_key.get_secret_value().startswith('REPLACE_') or len(self.api_key.get_secret_value()) < 32:
            raise ValueError('API key must have at least 32 characters')
        if not self.refresh_token.get_secret_value().strip() or self.refresh_token.get_secret_value().startswith('REPLACE_'):
            raise ValueError('Main account refresh token is required')
        ids={self.main_account_id}
        tokens={self.refresh_token.get_secret_value().strip()}
        for account in self.auxiliary_accounts:
            token=account.refresh_token.get_secret_value().strip()
            if account.user_id in ids or not token or token.startswith('REPLACE_') or token in tokens:
                raise ValueError('Auxiliary accounts must have distinct IDs and refresh tokens')
            ids.add(account.user_id)
            tokens.add(token)
        if '\r' in self.cookie.get_secret_value() or '\n' in self.cookie.get_secret_value():
            raise ValueError('Invalid cookie newline')
        if (not self.storage_root.is_absolute() or not self.mount_point.is_absolute()
                or self.mount_point == Path('/') or not self.storage_root.is_relative_to(self.mount_point)):
            raise ValueError('Explicit non-root archive mount required')
        if not self.all_archive_min_free_gib < self.all_image_min_free_gib < self.secondary_image_min_free_gib:
            raise ValueError('Disk thresholds must be strictly ordered')
        if self.archive_low_watermark is not None and self.archive_low_watermark>=self.archive_capacity:
            raise ValueError('Archive low watermark must be below capacity')
        if self.reclaim_originals and not self.enable_compression:
            raise ValueError('Original reclaim requires compression rollout')
        if self.enable_secondary_images and not (self.enable_compression and self.reclaim_originals):
            raise ValueError('Secondary images require compression and original reclaim rollout')
        if self.compression_workers*self.codec_threads>24:
            raise ValueError('Compression threads exceed current 24-thread safety budget')
        return self

    def disk_policy(self):
        return DiskAdmissionPolicy(self.secondary_image_min_free_gib*GIB,
                                   self.all_image_min_free_gib*GIB,
                                   self.all_archive_min_free_gib*GIB,
                                   secondary_images_ready=self.enable_secondary_images)

    def adapter_settings(self):
        """Fixed internal knobs for the reused read-only transport/materializer.
        No old env, no auto-bookmark, no old queue or database globals.
        """
        return SimpleNamespace(
            pixiv_refresh_token=self.refresh_token.get_secret_value(),
            pixiv_cookie=self.cookie.get_secret_value(),
            pixiv_primary_user_id=self.main_account_id,
            pixiv_rate_limit_prefix='pixiv:v10:rate',
            pixiv_request_interval_seconds=self.request_interval_seconds,
            pixiv_global_request_interval_seconds=(self.request_interval_seconds if self.global_request_interval_seconds is None else self.global_request_interval_seconds),
            pixiv_rate_limit_cooldown_seconds=300,
            pixiv_auth_failure_cooldown_seconds=300,
            download_timeout_seconds=120,
            pixiv_web_user_agent='Mozilla/5.0',
            pixiv_web_accept_language='zh-CN,zh;q=0.9,en;q=0.8',
            pixiv_web_locale='zh-CN',
            series_max_pages=100,series_max_works=2000,
            storage_root=self.storage_root,
            storage_min_free_bytes=self.all_archive_min_free_gib*GIB,
            pixiv_image_resume_enabled=False,pixiv_image_resume_ttl_seconds=86400,
            max_asset_bytes=150*1024**2,ugoira_prefer_original=True,
            ugoira_generate_mp4=True,ugoira_keep_extracted_frames=False,
            ugoira_max_frames=10000,ugoira_max_uncompressed_bytes=2*1024**3,
            ffmpeg_binary='ffmpeg',ugoira_conversion_timeout_seconds=600,
        )
