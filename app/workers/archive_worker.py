from __future__ import annotations

import asyncio
import logging
import time
import os
import signal
import socket

from sqlalchemy import update

from app.clients.pixivpy_client import PixivPyClient
from app.core.config import get_settings
from app.workers.pool import consumer_name, heartbeat_key, verify_worker_identity
from app.workers.async_pool import active_account_matches, run_consumer_pool, slot_consumer, slot_heartbeat
from app.core.pixiv_rate_limit import PixivRateLimiter
from app.core.logging import configure_logging, job_id_ctx
from app.core.maintenance import maintenance_active, MaintenanceWriter
from app.core.errors import PixivAuthError, PixivUnavailableError, is_retryable_archive_error
from app.core.redis_client import close_redis, get_redis
from app.core.schema_version import ensure_schema_version
from app.db.session import SessionLocal, engine
from app.models.work import SeriesMember, WorkType, normalize_work_kind
from app.services.archive_jobs import ArchiveJobQueue
from app.services.cache_service import CacheService
from app.services.work_sources import record_work_sources

logger = logging.getLogger(__name__)


class ArchiveWorker:
    """执行真正的 Pixiv 归档任务，并负责失败重试与死信落盘。"""

    def __init__(self, slot: int = 0) -> None:
        """初始化 Redis 队列、Pixiv 客户端和 worker 身份。"""
        self.settings = get_settings()
        self.redis = get_redis()
        self.queue = ArchiveJobQueue(self.redis)
        self.client = PixivPyClient()
        self.stop_event = asyncio.Event()
        self.slot = slot
        self.consumer = slot_consumer(consumer_name(self.settings, socket.gethostname(), os.getpid()), slot)
        self.circuit = PixivRateLimiter(self.redis)
        self.pool_index = getattr(self.settings, "pixiv_pool_worker_index", 0)
        self.pool_ready = not (self.pool_index or self.slot)
        self._heartbeat_task: asyncio.Task | None = None

    async def run(self) -> None:
        """启动归档 worker 主循环，持续提升到期重试并消费新任务。"""
        if self.settings.schema_check_on_startup:
            await ensure_schema_version(engine)
        await self.queue.ensure_group()
        logger.info("archive_worker_started", extra={"consumer": self.consumer})
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            while not self.stop_event.is_set():
                if await maintenance_active(self.redis):
                    await asyncio.sleep(2)
                    continue
                if not await self.circuit.wait_for_consumer(self.stop_event):
                    break
                if getattr(self.settings, 'pixiv_worker_count', 0):
                    try:
                        async with SessionLocal() as session:
                            self.pool_ready = await verify_worker_identity(
                                self.settings, self.client, session, require_active=bool(self.pool_index))
                    except Exception as exc:
                        self.pool_ready = False
                        logger.warning("pool_worker_auth_wait", extra={"error_type": type(exc).__name__, "consumer": self.consumer})
                    if not self.pool_ready:
                        try:
                            await asyncio.wait_for(self.stop_event.wait(), timeout=30)
                        except asyncio.TimeoutError:
                            pass
                        continue
                if self.slot and not self.pool_index:
                    try:
                        async with SessionLocal() as session:
                            self.pool_ready = await active_account_matches(self.settings, self.client, session)
                    except Exception as exc:
                        self.pool_ready = False
                        logger.warning('consumer_auth_wait', extra={'consumer': self.consumer, 'error_type': type(exc).__name__})
                    if not self.pool_ready:
                        try:
                            await asyncio.wait_for(self.stop_event.wait(), timeout=10)
                        except asyncio.TimeoutError:
                            pass
                        continue
                promoted = await self.queue.promote_due_retries() if not self.slot else 0
                if promoted:
                    logger.info(
                        "archive_retry_promoted",
                        extra={"count": promoted},
                    )
                if not await self.circuit.wait_for_consumer(self.stop_event):
                    break
                item = await self.queue.read_one(
                    self.consumer,
                    block_ms=self.settings.archive_worker_block_ms,
                )
                if item is None:
                    continue
                stream_id, job_id = item
                await self._process(stream_id, job_id)
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                try:
                    await self._heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._heartbeat_task = None

        logger.info("archive_worker_stopped", extra={"consumer": self.consumer})

    async def _process(self, stream_id: str, job_id: str) -> None:
        """处理单个归档任务，并按错误类型决定重试或进入 DLQ。"""
        job = await self.queue.mark_running(job_id, self.consumer)
        if job is None:
            await self.queue.ack(stream_id)
            return

        job_token = job_id_ctx.set(job_id)
        started = time.monotonic()
        logger.info(
            "archive_job_started",
            extra={
                "job_id": job_id,
                "pixiv_id": job["pixiv_id"],
                "kind": job["kind"],
                "attempts": job["attempts"],
            },
        )
        lease_task = asyncio.create_task(self._touch_job_lease(stream_id))
        acknowledge = False
        try:
            async with MaintenanceWriter(self.redis), SessionLocal() as session:
                service = CacheService(session, self.client, redis_client=self.redis)
                service.auxiliary_auth = bool(self.slot or self.pool_index)
                result = await service._get(
                    int(job["pixiv_id"]),
                    WorkType(job["kind"]),
                    refresh=True,
                    bypass_ttl=bool(job["force_refresh"]),
                    bookmark_if_missing=bool(job.get("bookmark_if_missing")),
                )
                if bool(job["force_refresh"]) and (
                    result.source.startswith("local-stale-")
                    or result.source == "local-lock-timeout"
                ):
                    # A readable local copy is useful to HTTP readers, but does
                    # not fulfill a queued request to validate the remote work.
                    raise PixivUnavailableError(
                        "Remote verification did not complete; retry the archive check"
                    )
                latest_job = await self.queue.mark_finalizing(job_id)
                await record_work_sources(
                    session,
                    str(result.pixiv_id),
                    (latest_job or job).get("source_ids") or [],
                    work_kind=normalize_work_kind(job["kind"]),
                )
            await self.queue.mark_succeeded(
                job_id,
                result.model_dump(mode="json"),
            )
            await self._update_series_member(job, "archived")
            logger.info("archive_job_succeeded", extra={"job_id": job_id, "pixiv_id": job["pixiv_id"],
                        "kind": job["kind"], "source_ids": (latest_job or job).get("source_ids") or [],
                        "duration_ms": round((time.monotonic()-started)*1000, 2)})
            acknowledge = True
        except Exception as exc:
            pool_auth_failure = bool((self.pool_index or self.slot) and isinstance(exc, PixivAuthError))
            if pool_auth_failure:
                self.pool_ready = False
            retryable = pool_auth_failure or is_retryable_archive_error(exc)
            attempts = int(job.get("attempts") or 0)
            if retryable and attempts < self.settings.archive_job_max_attempts:
                delay = self.queue.retry_delay_seconds(attempts)
                await self.queue.schedule_retry(
                    stream_id,
                    job_id,
                    exc,
                    delay_seconds=delay,
                )
                logger.warning(
                    "archive_job_retry_scheduled",
                    extra={
                        "job_id": job_id,
                        "pixiv_id": job["pixiv_id"],
                        "attempts": attempts,
                        "retry_in_seconds": delay,
                        "error_type": exc.__class__.__name__,
                        "duration_ms": round((time.monotonic()-started)*1000, 2),
                    },
                )
            else:
                reason = "retry_exhausted" if retryable else "non_retryable"
                await self.queue.mark_dead(job_id, exc, reason=reason)
                await self._update_series_member(job, "failed", exc)
                logger.error(
                    "archive_job_dead",
                    extra={
                        "job_id": job_id,
                        "pixiv_id": job["pixiv_id"],
                        "attempts": attempts,
                        "dead_reason": reason,
                        "error_type": exc.__class__.__name__,
                    },
                    exc_info=True,
                )
                acknowledge = True
        finally:
            lease_task.cancel()
            try:
                await lease_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("archive_job_lease_failed", extra={"job_id": job_id})
            finally:
                job_id_ctx.reset(job_token)
        if acknowledge:
            await self.queue.ack(stream_id)

    async def _update_series_member(self, job: dict, status: str, exc: Exception | None = None) -> None:
        """归档终态回写到合集成员记录；不记录包含凭据的上游异常正文。"""
        try:
            async with MaintenanceWriter(self.redis), SessionLocal() as session:
                await session.execute(
                    update(SeriesMember)
                    .where(
                        SeriesMember.work_id == str(job["pixiv_id"]),
                        SeriesMember.series_type == (
                            "novel" if normalize_work_kind(job["kind"]) == "novel" else "manga"
                        ),
                    )
                    .values(
                        status=status,
                        last_error=exc.__class__.__name__ if exc else None,
                    )
                )
                await session.commit()
        except Exception:
            logger.exception("series_member_status_write_failed", extra={
                "pixiv_id": job["pixiv_id"], "job_id": job.get("job_id"),
            })

    async def _touch_job_lease(self, stream_id: str) -> None:
        """长任务执行期间持续刷新 Stream pending lease。"""
        interval = max(5, self.settings.archive_job_claim_idle_ms // 3000)
        while True:
            await asyncio.sleep(interval)
            await self.queue.touch(stream_id, self.consumer)

    async def _heartbeat_loop(self) -> None:
        """周期写入 worker heartbeat，供健康检查与运维 API 使用。"""
        interval = max(2, self.settings.archive_worker_heartbeat_ttl_seconds // 3)
        while True:
            await self._heartbeat()
            await asyncio.sleep(interval)

    async def _heartbeat(self) -> None:
        """写入一次 archive worker heartbeat。"""
        await self.redis.set(
            slot_heartbeat(heartbeat_key(self.settings.archive_worker_heartbeat_key, self.pool_index), self.slot),
            self.consumer if self.pool_ready else 'waiting_auth',
            ex=self.settings.archive_worker_heartbeat_ttl_seconds,
        )

    def stop(self) -> None:
        """请求 worker 在当前任务结束后优雅退出。"""
        self.stop_event.set()


async def main() -> None:
    """archive worker 进程入口。"""
    configure_logging()
    settings = get_settings()
    count = 1 if settings.pixiv_pool_worker_index else settings.pixiv_archive_concurrency
    if count > 1 and settings.pixiv_request_interval_seconds <= 0:
        raise ValueError("Concurrent consumers require positive request pacing")
    workers = [ArchiveWorker(slot=i) for i in range(count)]
    def stop_all():
        for worker in workers:
            worker.stop()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(name, stop_all)
        except NotImplementedError:
            pass
    try:
        await run_consumer_pool(workers)
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
