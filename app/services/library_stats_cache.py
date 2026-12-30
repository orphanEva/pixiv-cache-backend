"""Background-only resource statistics. MySQL remains the source of truth."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time
from uuid import uuid4

from sqlalchemy import text

from app.core.config import get_settings
from app.core.redis_client import get_redis
from app.db.session import SessionLocal
from app.schemas.library import LibraryStatsSnapshot
from app.services.library_service import LibraryService

logger = logging.getLogger(__name__)

# Co-locate keys for atomic publication, including on Redis Cluster.
SNAPSHOT_KEY = "pixiv:{library-stats}:snapshot:v1"
LOCK_KEY = "pixiv:{library-stats}:lock:v1"
RETRY_KEY = "pixiv:{library-stats}:retry:v1"
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
_PUBLISH = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('SET', KEYS[2], ARGV[2])
  redis.call('DEL', KEYS[3])
  return 1
end
return 0
"""
_BACKOFF = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('SET', KEYS[2], '1', 'EX', 60)
  return 1
end
return 0
"""


class LibraryStatsCache:
    def __init__(self):
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.last: LibraryStatsSnapshot | None = None
        self.refreshing = False

    @staticmethod
    def age(snapshot: LibraryStatsSnapshot) -> float:
        return (datetime.now(timezone.utc) - snapshot.updated_at).total_seconds()

    async def read(self) -> LibraryStatsSnapshot | None:
        """Never run SQL from an HTTP request, even on a cache miss."""
        try:
            raw = await asyncio.wait_for(get_redis().get(SNAPSHOT_KEY), timeout=2)
            if raw:
                self.last = LibraryStatsSnapshot.model_validate_json(raw)
            else:
                self.last = None
            if self.last is not None:
                return self.last.model_copy(update={
                    "stale": self.age(self.last) >= get_settings().library_stats_refresh_seconds
                })
        except Exception:
            logger.warning("library_stats_cache_read_failed")
            if self.last is not None:
                return self.last.model_copy(update={"stale": True})
        return None

    def request_refresh(self):
        # Coalesce repeated clicks in this process. Other processes share the lock.
        if not self.refreshing:
            self.wake.set()

    async def refresh(self, force: bool = False):
        settings = get_settings()
        redis = get_redis()
        token = uuid4().hex
        # Lease exceeds the entire SQL timeout; token-checked atomic publication
        # prevents an expired owner from overwriting a newer snapshot.
        acquired = False
        started = time.monotonic()
        try:
            acquired = bool(await asyncio.wait_for(redis.set(
                LOCK_KEY, token, nx=True, ex=settings.library_stats_timeout_seconds + 30
            ), timeout=2))
            if not acquired:
                return
            if await asyncio.wait_for(redis.exists(RETRY_KEY), timeout=2):
                return
            raw = await asyncio.wait_for(redis.get(SNAPSHOT_KEY), timeout=2)
            if raw:
                try:
                    last = LibraryStatsSnapshot.model_validate_json(raw)
                except ValueError:
                    last = None
                if not force and last is not None and self.age(last) < settings.library_stats_refresh_seconds:
                    return
            async with asyncio.timeout(settings.library_stats_timeout_seconds):
                async with SessionLocal() as session:
                    # Server-side guard: a runaway stats SELECT self-terminates
                    # after the configured budget instead of lingering as an
                    # orphan query once the Python-side timeout cancels it.
                    await session.execute(text(
                        "SET SESSION max_execution_time = "
                        f"{settings.library_stats_sql_timeout_seconds * 1000}"
                    ))
                    result = await LibraryService(session).stats()
            snapshot = LibraryStatsSnapshot(**result.model_dump(), updated_at=datetime.now(timezone.utc))
            published = await asyncio.wait_for(redis.eval(
                _PUBLISH, 3, LOCK_KEY, SNAPSHOT_KEY, RETRY_KEY, token, snapshot.model_dump_json()
            ), timeout=2)
            if published:
                self.last = snapshot
                logger.info("library_stats_refreshed", extra={"duration_ms": round((time.monotonic()-started)*1000, 2)})
            else:
                logger.warning("library_stats_lease_lost")
        except Exception as exc:
            logger.warning("library_stats_refresh_failed", extra={
                "error_type": type(exc).__name__, "duration_ms": round((time.monotonic()-started)*1000, 2)
            })
            if acquired:
                try:
                    await asyncio.wait_for(redis.eval(_BACKOFF, 2, LOCK_KEY, RETRY_KEY, token), timeout=2)
                except Exception:
                    logger.warning("library_stats_backoff_failed")
        finally:
            if acquired:
                try:
                    await asyncio.wait_for(redis.eval(_RELEASE, 1, LOCK_KEY, token), timeout=2)
                except Exception:
                    logger.warning("library_stats_lock_release_failed")

    async def run(self):
        # Periodic checks are cheap; due time is checked under the distributed lock.
        while True:
            force = self.wake.is_set()
            self.wake.clear()
            self.refreshing = True
            try:
                await self.refresh(force)
            finally:
                self.refreshing = False
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=30)
            except TimeoutError:
                pass

    def start(self):
        self.task = asyncio.create_task(self.run(), name="library-stats-refresh")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task = None


library_stats_cache = LibraryStatsCache()
