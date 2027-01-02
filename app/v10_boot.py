"""Production V10 dependency assembly, never imports V9 session or settings."""
from __future__ import annotations

import hashlib
import asyncio
import shutil
from contextlib import AsyncExitStack

import redis.asyncio as redis
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.clients.pixivpy_client import PixivPyClient
from app.core.pixiv_rate_limit import PixivRateLimiter
from app.core.v10_config import V10Settings
from app.core.v10_mount import ArchiveMount
from app.services.v10_runtime import assemble_runtime
from app.storage.local_storage import LocalStorage
from app.storage.transparent_storage import JxlCodec
from app.storage.v10_codec_selftest import verify_codec
from app.v10_app import create_app


async def verify_redis(client):
    """Read-only deployment checks. Never issue CONFIG SET or FLUSH commands."""
    if not await client.ping():
        raise RuntimeError('Redis is unreachable')
    persistence=await client.info('persistence')
    config=await client.config_get('maxmemory-policy')
    if (int(persistence.get('aof_enabled',0))!=1
            or persistence.get('aof_last_write_status')!='ok'
            or config.get('maxmemory-policy')!='noeviction'):
        raise RuntimeError('V10 Redis requires healthy AOF and noeviction')


def build_app(settings: V10Settings, *, engine_factory=create_async_engine,
              redis_factory=redis.from_url, client_factory=PixivPyClient,
              storage_factory=LocalStorage, verify_queue=verify_redis):
    """No connection or credential exchange until ASGI lifespan / explicit resume."""
    mount=ArchiveMount.verify(settings.storage_root,settings.mount_point,settings.deployment_id)
    if settings.enable_compression and not all(shutil.which(name) for name in ('cjxl','djxl')):
        raise RuntimeError('JPEG XL tools are missing')
    if not shutil.which('ffmpeg'):
        raise RuntimeError('FFmpeg is missing')
    adapter=settings.adapter_settings()
    adapter.storage_root=mount.root
    client_redis=redis_factory(settings.redis_url.get_secret_value(),decode_responses=True,
                        socket_connect_timeout=5,socket_timeout=10,health_check_interval=30)
    engine=engine_factory(settings.database_url.get_secret_value(),pool_pre_ping=True,
                          pool_size=8,max_overflow=4,pool_recycle=1800,hide_parameters=True,
                          connect_args={'connect_timeout':10})
    sessions=async_sessionmaker(engine,expire_on_commit=False)
    # Use a stable non-secret identity, not the rotating token; share App/Web/CDN pacing.
    limiter=PixivRateLimiter(client_redis,credential='v10-primary:'+settings.main_account_id,
                             interval_seconds=settings.request_interval_seconds,settings=adapter,
                             shared_identity='v10-primary:'+settings.main_account_id)
    client=client_factory(rate_limiter=limiter,refresh_token=adapter.pixiv_refresh_token,
                         cookie=adapter.pixiv_cookie,expected_user_id=settings.main_account_id,settings=adapter)
    materializer=storage_factory(settings=adapter,rate_limiter=limiter,mount_guard=mount)
    http=materializer.create_http_client()
    materializer.shared_http_client=http
    auxiliary=[]
    auxiliary_http=[]
    for profile in settings.auxiliary_accounts:
        helper_limiter=PixivRateLimiter(client_redis,account_id=profile.user_id,
            shared_identity='v10-primary:'+settings.main_account_id,interval_seconds=settings.request_interval_seconds,
            settings=adapter)
        helper=client_factory(rate_limiter=helper_limiter,refresh_token=profile.refresh_token.get_secret_value(),
            cookie='',expected_user_id=profile.user_id,public_only=True,settings=adapter)
        helper_materializer=storage_factory(settings=adapter,rate_limiter=helper_limiter,mount_guard=mount)
        helper_http=helper_materializer.create_http_client()
        helper_materializer.shared_http_client=helper_http
        auxiliary.append((profile.user_id,helper,helper_materializer))
        auxiliary_http.append(helper_http)
    db=make_url(settings.database_url.get_secret_value())
    dbid=hashlib.sha256(f'{db.host}:{db.port or 3306}/{db.database}'.encode()).hexdigest()
    runtime=assemble_runtime(sessions=sessions,redis=client_redis,client=client,materializer=materializer,
        storage_root=settings.storage_root,mount_point=settings.mount_point,main_account_id=settings.main_account_id,
        deployment_id=settings.deployment_id,volume_id=settings.deployment_id,database_identity=dbid,
        require_empty_redis=True,disk_policy=settings.disk_policy(),avatar_http_client=http,
        codec=JxlCodec(threads=settings.codec_threads),allow_sync=settings.enable_sync,
        allow_compression=settings.enable_compression,archive_workers=settings.archive_workers,
        compression_workers=settings.compression_workers,archive_capacity=settings.archive_capacity,
        compression_capacity=settings.compression_capacity,auxiliary_clients=auxiliary,allow_reclaim=settings.reclaim_originals,
        archive_low_watermark=settings.archive_low_watermark)
    async def verify():
        await verify_queue(client_redis)
        if settings.reclaim_originals:
            await asyncio.to_thread(verify_codec,runtime.compression.storage.codec)
            runtime.secondary_gate.mark_verified()
    async def close():
        async with AsyncExitStack() as stack:
            stack.push_async_callback(engine.dispose)
            stack.push_async_callback(client_redis.aclose)
            stack.push_async_callback(http.aclose)
            stack.callback(client.api.requests.close)
            for (_,helper,_),helper_http in zip(auxiliary,auxiliary_http):
                stack.push_async_callback(helper_http.aclose)
                stack.callback(helper.api.requests.close)
    app=create_app(runtime,api_key=settings.api_key.get_secret_value(),
                   verify_dependencies=verify,close_dependencies=close)
    app.state.runtime=runtime
    return app


def create_production_app():
    from app.services.v10_monitor import configure_logging
    configure_logging()
    return build_app(V10Settings())
