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
from app.core.logging import configure_logging, job_id_ctx
from app.core.maintenance import maintenance_active, MaintenanceWriter
from app.core.errors import PixivAuthError, PixivUnavailableError, PixivAuthenticationUnavailableError, PrimaryArchiveRequired, archive_dead_reason, is_retryable_archive_error
from app.core.pixiv_rate_limit import PixivRateLimiter
from app.clients.account_client_pool import profiles
from app.workers.account_dispatch import AccountDispatcher
from app.core.redis_client import close_redis, get_redis
from app.core.schema_version import ensure_schema_version
from app.db.session import SessionLocal, engine
from app.models.work import SeriesMember, WorkType, normalize_work_kind
from app.services.archive_jobs import ArchiveJobQueue
from app.services.cache_service import CacheService
from app.services.resource_status import ResourceCooldown
from app.services.work_sources import record_work_sources

logger = logging.getLogger(__name__)


class ArchiveWorker:
    """执行真正的 Pixiv 归档任务，并负责失败重试与死信落盘。"""

    def __init__(self) -> None:
        """初始化 Redis 队列、Pixiv 客户端和 worker 身份。"""
        self.settings = get_settings()
        self.redis = get_redis()
        self.queue = ArchiveJobQueue(self.redis)
        self.client = PixivPyClient()
        self.circuit = PixivRateLimiter(self.redis)
        self.stop_event = asyncio.Event()
        self.consumer = f"{socket.gethostname()}-{os.getpid()}"
        self._heartbeat_task: asyncio.Task | None = None
        self._download_clients = {}

    async def run(self) -> None:
        """启动归档 worker 主循环，持续提升到期重试并消费新任务。"""
        if self.settings.schema_check_on_startup:
            await ensure_schema_version(engine)
        await self.queue.ensure_group()
        await self.queue.protect_legacy_active()
        logger.info("archive_worker_started", extra={"consumer": self.consumer})
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            configured = profiles(self.settings, os.environ)
            if configured:
                await AccountDispatcher(self, configured).run()
                return
            while not self.stop_event.is_set():
                from app.storage.local_storage import LocalStorage
                if (await asyncio.to_thread(LocalStorage().space_status))["paused"]:
                    await asyncio.sleep(10)
                    continue
                if await maintenance_active(self.redis):
                    await asyncio.sleep(2)
                    continue
                if not await self.circuit.wait_for_consumer(self.stop_event):
                    break
                if not await self.client.worker_auth_ready():
                    await asyncio.sleep(2)
                    continue
                promoted = await self.queue.promote_due_retries()
                if promoted:
                    logger.info(
                        "archive_retry_promoted",
                        extra={"count": promoted},
                    )
                item = await self.queue.read_one(
                    self.consumer,
                    block_ms=self.settings.archive_worker_block_ms,
                )
                if item is None:
                    continue
                stream_id, job_id = item
                job = await self.queue.get(job_id)
                if job and job.get('status') in {'queued', 'running', 'finalizing'}:
                    pinned = job.get('required_account')
                    user_id = job.get('required_user_id')
                    if (pinned not in (None, '', '0', 0) or
                            (user_id and user_id != getattr(self.client, 'expected_user_id', None))):
                        await self.queue.schedule_retry(
                            stream_id, job_id, PixivAuthenticationUnavailableError('Assigned account unavailable'),
                            delay_seconds=60)
                        continue
                await self._process(stream_id, job_id)
        finally:
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                try:
                    await self._heartbeat_task
                except asyncio.CancelledError:
                    pass
                self._heartbeat_task = None
            for http in self._download_clients.values():
                await http.aclose()
            self._download_clients.clear()

        logger.info("archive_worker_stopped", extra={"consumer": self.consumer})

    async def _process(self, stream_id: str, job_id: str, *, account_index=0, client=None) -> bool:
        """处理单个归档任务，并按错误类型决定重试或进入 DLQ。"""
        job = await self.queue.mark_running(job_id, self.consumer)
        if job is None:
            await self.queue.ack(stream_id)
            return

        account_label = f'account-{account_index}' if account_index else 'primary'
        if account_index or getattr(self.settings, 'pixiv_account_count', 0):
            await self.redis.hset(self.queue.status_key(job_id),'execution_account',account_label)
        job_token = job_id_ctx.set(job_id)
        started = time.monotonic()
        logger.info(
            "archive_job_started",
            extra={
                "job_id": job_id,
                "pixiv_id": job["pixiv_id"],
                "kind": job["kind"],
                "attempts": job["attempts"], "execution_account": account_label,
            },
        )
        lease_task = asyncio.create_task(self._touch_job_lease(stream_id))
        acknowledge = False
        auth_failed = False
        outcome = None
        try:
            assigned_client = client if client is not None else self.client
            # A queued job may have been merged/pinned after dispatcher selection.
            # Revalidate the persisted pin before any remote request.
            pin = job.get("required_account")
            uid = job.get("required_user_id")
            if ((pin not in (None, "") and int(pin) != account_index)
                    or (uid and uid != getattr(assigned_client, "expected_user_id", None))):
                await self.queue.schedule_retry(stream_id, job_id,
                    PixivAuthenticationUnavailableError("Assigned account unavailable"),
                    delay_seconds=60, refund_attempt=True)
                return False
            if job.get("primary_only") == "1" and account_index != 0:
                raise PrimaryArchiveRequired("Primary-only job")
            async with MaintenanceWriter(self.redis), SessionLocal() as session:
                service = CacheService(session, client if client is not None else self.client, redis_client=self.redis)
                if getattr(self.settings, "resource_status_enabled", False):
                    service.resource_job = job
                if hasattr(self, "_download_clients") and hasattr(service, "storage"):
                    if account_index not in self._download_clients:
                        self._download_clients[account_index] = service.storage.create_http_client()
                    service.storage.shared_http_client = self._download_clients[account_index]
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
                        "execution_account": account_label,
                        "duration_ms": round((time.monotonic()-started)*1000, 2)})
            acknowledge = True
            outcome = "succeeded"
        except ResourceCooldown as exc:
            # This job did not probe Pixiv. Keep the existing durable observation
            # and retire only this redundant queue entry.
            await self.queue.mark_dead(job_id, exc, reason="resource_cooldown")
            logger.info("archive_resource_check_skipped", extra={
                "job_id": job_id, "pixiv_id": job["pixiv_id"], "execution_account": account_label})
            acknowledge = True
            outcome = "route_deferred"
        except PrimaryArchiveRequired as exc:
            if not account_index:
                raise
            # Only a local routing decision; never redirect a remote 401/403/429.
            if job.get("explicit_recheck_account") == "1":
                await self.queue.mark_dead(job_id, exc, reason="account_ineligible")
                acknowledge = True
            else:
                await self.queue.schedule_retry(stream_id,job_id,exc,delay_seconds=1,primary_only=True)
            logger.info('archive_job_primary_required',extra={'job_id':job_id,'execution_account':account_label})
            outcome = "route_deferred"
        except (PixivAuthenticationUnavailableError, PixivAuthError) as exc:
            auth_failed = True
            assigned_client = client if client is not None else self.client
            if isinstance(exc, PixivAuthError):
                await assigned_client.rate_limiter.mark_auth_failure()
            # Keep an already attempted job on its original lane. Never use
            # another account to retry an upstream authentication denial.
            await self.queue.schedule_retry(
                stream_id, job_id, exc, delay_seconds=60, refund_attempt=True,
                required_account=account_index,
                required_user_id=getattr(assigned_client, 'expected_user_id', None),
            )
            outcome = "auth_deferred"
            logger.warning('archive_job_auth_deferred', extra={
                'job_id': job_id, 'execution_account': account_label, 'error_type': type(exc).__name__,
            })
        except Exception as exc:
            retryable = is_retryable_archive_error(exc)
            attempts = int(job.get("attempts") or 0)
            if retryable and attempts < self.settings.archive_job_max_attempts:
                delay = self.queue.retry_delay_seconds(attempts)
                # Network/rate-limit retries stay on the same verified identity.
                # Local DB conflicts remain eligible for ordinary safe scheduling.
                pinned = isinstance(exc, PixivUnavailableError) and account_index != 0
                if pinned:
                    await self.queue.schedule_retry(
                        stream_id, job_id, exc, delay_seconds=delay,
                        required_account=account_index,
                        required_user_id=getattr(client, 'expected_user_id', None))
                else:
                    await self.queue.schedule_retry(stream_id, job_id, exc, delay_seconds=delay)
                outcome = "retried"
                logger.warning(
                    "archive_job_retry_scheduled",
                    extra={
                        "job_id": job_id,
                        "pixiv_id": job["pixiv_id"],
                        "attempts": attempts,
                        "retry_in_seconds": delay,
                        "execution_account": account_label,
                        "error_type": exc.__class__.__name__,
                        "duration_ms": round((time.monotonic()-started)*1000, 2),
                    },
                )
            else:
                reason = archive_dead_reason(exc, account_index=account_index, retryable=retryable)
                await self.queue.mark_dead(job_id, exc, reason=reason)
                await self._update_series_member(job, "failed", exc)
                logger.error(
                    "archive_job_dead",
                    extra={
                        "job_id": job_id,
                        "pixiv_id": job["pixiv_id"],
                        "attempts": attempts,
                        "dead_reason": reason,
                        "execution_account": account_label,
                        "error_type": exc.__class__.__name__,
                    },
                    exc_info=True,
                )
                acknowledge = True
                outcome = "dead"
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
        if outcome is not None and hasattr(self.queue, "record_account_event"):
            try:
                await self.queue.record_account_event(account_label, outcome, int((time.monotonic()-started)*1000))
            except Exception:
                logger.warning("archive_account_metrics_failed", extra={"execution_account": account_label})
        return auth_failed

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
            self.settings.archive_worker_heartbeat_key,
            self.consumer,
            ex=self.settings.archive_worker_heartbeat_ttl_seconds,
        )

    def stop(self) -> None:
        """请求 worker 在当前任务结束后优雅退出。"""
        self.stop_event.set()


async def main() -> None:
    """archive worker 进程入口。"""
    configure_logging()
    worker = ArchiveWorker()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(name, worker.stop)
        except NotImplementedError:
            pass
    try:
        await worker.run()
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
