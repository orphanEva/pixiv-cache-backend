"""Local library dashboard and phase-one AI request staging.

No inference, remote Pixiv request or automatic work discovery is performed here.
Redis staging records are not a replacement for the future durable AI job ledger.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import get_redis
from app.core.security import cache_read_allowed
from app.db.session import get_session
from app.models.work import PixivWork

router = APIRouter(tags=["dashboard"])
MODE_KEY = "pixiv:dashboard:ai:modes"
REQUEST_KEY = "pixiv:dashboard:ai:requests"
MAX_REQUESTS = 2000
Mode = Literal["manual", "automatic"]
Action = Literal["annotate", "audio"]


class ModeUpdate(BaseModel):
    annotation_mode: Mode
    audio_mode: Mode


class StageRequest(BaseModel):
    action: Action
    work_ids: list[int] = Field(min_length=1, max_length=100)


async def get_modes() -> dict:
    modes = await get_redis().hgetall(MODE_KEY)
    return {key: modes.get(key, "manual") for key in ("annotation_mode", "audio_mode")}


@router.get("/api/dashboard/ai/settings")
async def ai_settings():
    return {**await get_modes(), "executor_ready": False,
            "automatic_scheduler_ready": False, "health_check_interval_seconds": 300,
            "storage": "redis_staging"}


@router.put("/api/dashboard/ai/settings")
async def save_ai_settings(body: ModeUpdate):
    await get_redis().hset(MODE_KEY, mapping=body.model_dump())
    return await ai_settings()


# A single hash makes cap and duplicate checks atomic; this is an intent list,
# not a runnable queue. A later migration must revalidate access and versions.
_STAGE = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then return 0 end
if redis.call('HLEN', KEYS[1]) >= tonumber(ARGV[3]) then return -1 end
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
return 1
"""


@router.post("/api/dashboard/ai/requests", status_code=202)
async def stage_requests(body: StageRequest, session: AsyncSession = Depends(get_session)):
    ids = list(dict.fromkeys(body.work_ids))
    if any(i <= 0 or i >= 10**19 for i in ids):
        raise HTTPException(422, "Invalid novel ID")
    works = (await session.execute(select(PixivWork).where(
        PixivWork.work_kind == "novel", PixivWork.id.in_([str(i) for i in ids])
    ))).scalars().all()
    by_id = {int(w.id): w for w in works}
    results = []
    for wid in ids:
        work = by_id.get(wid)
        if work is None or not cache_read_allowed(work.status.value) or not work.novel_content:
            results.append({"work_id": wid, "status": "rejected", "reason": "local content unavailable"})
            continue
        key = f"{wid}:{work.current_version_no}:{body.action}"
        value = {"request_id": key, "work_id": wid, "version": work.current_version_no,
                 "version_token": work.version_token, "action": body.action,
                 "status": "waiting_for_executor",
                 "created_at": datetime.now(timezone.utc).isoformat()}
        result = await get_redis().eval(_STAGE, 1, REQUEST_KEY, key,
                                        json.dumps(value), MAX_REQUESTS)
        results.append({**value, "status": "waiting_for_executor" if result == 1 else
                        "duplicate" if result == 0 else "capacity_reached"})
    return {"items": results, "executor_ready": False}


@router.get("/api/dashboard/ai/requests")
async def list_requests(page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=100)):
    values = await get_redis().hvals(REQUEST_KEY)
    items = sorted((json.loads(v) for v in values), key=lambda v: v["created_at"], reverse=True)
    start = (page - 1) * page_size
    return {"items": items[start:start + page_size],
            "pagination": {"page": page, "page_size": page_size, "total": len(items),
                           "pages": (len(items) + page_size - 1) // page_size}}


@router.delete("/api/dashboard/ai/requests/{request_id}")
async def cancel_request(request_id: str):
    if not re.fullmatch(r"[1-9][0-9]{0,18}:[1-9][0-9]*:(annotate|audio)", request_id):
        raise HTTPException(422, "Invalid request ID")
    if not await get_redis().hdel(REQUEST_KEY, request_id):
        raise HTTPException(404, "Request not found")
    return {"cancelled": True}


Component = Literal["api", "archive", "sync", "media", "integrity", "supervisor"]
LOG_FIELDS = ("ts", "level", "component", "pid", "job_id", "source_id", "pixiv_id",
              "author_id", "error_type", "duration_ms", "status_code", "pages", "queued",
              "discovered", "complete", "dead_reason", "execution_account")


def read_log_tail(path: Path, limit: int, level: str | None) -> list[dict]:
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 262144))
            data = f.read(262144)
    except FileNotFoundError:
        return []
    lines = data.splitlines()
    if size > 262144:
        lines = lines[1:]
    items = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(entry, dict) or (level and entry.get("level") != level):
            continue
        # Avoid arbitrary exception bodies, HTTP URLs, headers and secrets.
        item = {k: entry[k] for k in LOG_FIELDS if k in entry and
                isinstance(entry[k], (str, int, float, bool))}
        msg = entry.get("message")
        item["message"] = msg if isinstance(msg, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,100}", msg) else "[detail omitted]"
        items.append(item)
        if len(items) >= limit:
            break
    return items


@router.get("/api/dashboard/logs")
async def logs(component: Component = "api", limit: int = Query(50, ge=1, le=100),
               level: Literal["INFO", "WARNING", "ERROR", "DEBUG"] | None = None):
    root = Path(os.getenv("PIXIV_LOG_DIR") or "/var/log/pixiv")
    items = await asyncio.to_thread(read_log_tail, root / (component + ".jsonl"), limit, level)
    return {"items": items, "filtered": True, "max_bytes": 262144}


# Queue monitoring reads local state only. Never contacts Pixiv or consumes a job.
from app.core.config import get_settings
from app.models.work import SyncSource, SyncSourceType
from app.services.archive_jobs import ArchiveJobQueue
from app.services.sync_jobs import SyncJobQueue
from sqlalchemy import func, tuple_

QueueState = Literal["queued", "running", "finalizing", "retry_wait", "succeeded", "failed", "dead"]
SyncState = Literal["queued", "running", "succeeded", "failed"]
_RESULT_FIELDS = ("complete", "pages", "discovered", "archive_jobs", "skipped_fresh",
                  "discovered_authors", "created_subscriptions", "discovered_series", "skipped")


def _queue_summary(job: dict) -> dict:
    fields = ("job_id", "status", "kind", "pixiv_id", "source_id", "source_ids",
              "attempts", "created_at", "started_at", "finished_at", "retry_at", "error_type",
              "display_title", "display_author_id", "display_author_name", "execution_account", "dead_reason", "priority")
    out = {k: job[k] for k in fields if k in job}
    # IDs remain exact in JavaScript; no raw exception, result or remote cursor.
    if "pixiv_id" in out:
        out["pixiv_id"] = str(out["pixiv_id"])
    result = job.get("result")
    if isinstance(result, dict):
        out["result"] = {k: result[k] for k in _RESULT_FIELDS
                         if k in result and isinstance(result[k], (bool, int))}
    return out


async def _sync_job_page(redis, prefix: str, cursor: int, status: str | None):
    """Bounded cursor scan over retained sync hashes, including pre-upgrade jobs.
    SCAN is not a stable snapshot; callers may restart to see new jobs.
    """
    rows = {}
    for _ in range(5):
        cursor, keys = await redis.scan(cursor=cursor, match=prefix + "*", count=100)
        keys = [k for k in keys if re.fullmatch(r"[0-9a-f]{32}", k[len(prefix):])]
        if keys:
            async with redis.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.hgetall(key)
                values = await pipe.execute()
            for raw in values:
                if not raw or not raw.get("job_id") or not raw.get("source_id"):
                    continue
                job = SyncJobQueue._decode(raw)
                if status is None or job.get("status") == status:
                    rows[job["job_id"]] = _queue_summary(job)
        if not cursor or len(rows) >= 30:
            break
    return sorted(rows.values(), key=lambda j: j.get("created_at", ""), reverse=True), cursor


async def _source_metadata(session: AsyncSession, ids: set[int]) -> dict:
    if not ids:
        return {}
    sources = (await session.execute(select(SyncSource).where(SyncSource.id.in_(ids)))).scalars().all()
    author_ids = {s.remote_user_id if s.remote_user_id != "self" else s.account_id
                  for s in sources if s.source_type == SyncSourceType.AUTHOR}
    author_ids.discard(None)
    names = {}
    if author_ids:
        names = dict((await session.execute(
            select(PixivWork.author_id, func.max(PixivWork.author_name))
            .where(PixivWork.author_id.in_(author_ids)).group_by(PixivWork.author_id)
        )).all())
    result = {}
    for s in sources:
        aid = (s.remote_user_id if s.remote_user_id != "self" else s.account_id) if s.source_type == SyncSourceType.AUTHOR else None
        result[s.id] = {"id": s.id, "type": s.source_type.value, "remote_user_id": s.remote_user_id,
                        "author_id": aid, "author_name": names.get(aid), "enabled": s.enabled,
                        "last_success_at": s.last_success_at, "next_run_at": s.next_run_at,
                        "continuation_pending": bool(s.scan_state_json)}
    return result


@router.get("/api/dashboard/queues/sync")
async def dashboard_sync_queue(status: SyncState | None = None,
                               cursor: str = Query("0", pattern=r"^[0-9]{1,20}$"),
                               session: AsyncSession = Depends(get_session)):
    if int(cursor) >= 2**64:
        raise HTTPException(422, "Invalid Redis cursor")
    settings = get_settings()
    items, next_cursor = await _sync_job_page(get_redis(), settings.sync_job_status_prefix, int(cursor), status)
    sources = await _source_metadata(session, {j["source_id"] for j in items})
    for job in items:
        job["source"] = sources.get(job["source_id"])
    return {"items": items, "next_cursor": str(next_cursor) if next_cursor else None,
            "retention_seconds": settings.sync_job_status_ttl_seconds,
            "snapshot": False}


@router.get("/api/dashboard/queues/archive")
async def dashboard_archive_queue(status: QueueState | None = None,
                                  page: int = Query(1, ge=1, le=1000000),
                                  page_size: int = Query(30, ge=1, le=100),
                                  lookup: str | None = Query(None, pattern=r"^(?:[1-9][0-9]{0,19}|[0-9a-fA-F]{32})$"),
                                  session: AsyncSession = Depends(get_session)):
    settings = get_settings()
    data = await ArchiveJobQueue(get_redis()).list_jobs(status=status, page=page, page_size=page_size, lookup=lookup)
    items = [_queue_summary(j) for j in data["items"]]
    identities = {(j["kind"], j["pixiv_id"]) for j in items}
    works = {}
    if identities:
        rows = (await session.execute(
            select(PixivWork.work_kind, PixivWork.id, PixivWork.title, PixivWork.author_id, PixivWork.author_name)
            .where(tuple_(PixivWork.work_kind, PixivWork.id).in_(identities))
        )).all()
        works = {(r.work_kind, r.id): r for r in rows}
    sources = await _source_metadata(session, {sid for j in items for sid in j.get("source_ids", [])})
    for job in items:
        work = works.get((job["kind"], job["pixiv_id"]))
        job["title"] = (work.title if work else None) or job.pop("display_title", None)
        job["author_id"] = (work.author_id if work else None) or job.pop("display_author_id", None)
        job["author_name"] = (work.author_name if work else None) or job.pop("display_author_name", None)
        for field in ("display_title", "display_author_id", "display_author_name"):
            job.pop(field, None)
        job["sources"] = [sources[sid] for sid in job.get("source_ids", []) if sid in sources]
    return {"items": items, "pagination": data["pagination"],
            **{key: data[key] for key in ("search_index_ready", "search_limited") if key in data},
            "retention_seconds": settings.archive_job_status_ttl_seconds}


@router.get("/api/dashboard/accounts/pool")
async def archive_account_pool():
    from app.workers.account_dispatch import heartbeat_key
    settings = get_settings()
    values = await get_redis().mget([heartbeat_key(settings,i) for i in range(settings.pixiv_account_count+1)])
    if not settings.pixiv_account_count:
        values = ['ready' if await get_redis().get(settings.archive_worker_heartbeat_key) else None]
    redis = get_redis()
    queue = ArchiveJobQueue(redis)
    accounts = []
    for i, value in enumerate(values):
        label = "primary" if i == 0 else f"account-{i}"
        raw = await redis.hgetall(queue.account_metrics_key(label))
        counts = {key: int(raw.get(key, 0)) for key in
                  ("succeeded", "dead", "retried", "route_deferred", "auth_deferred", "duration_ms")}
        terminal = counts["succeeded"] + counts["dead"]
        accounts.append({"index": i, "state": value or "offline", "metrics": counts,
                         "success_rate": counts["succeeded"] / terminal if terminal else None})
    # Current work IDs only; no credentials, remote URL or error bodies.
    for state in ("running", "finalizing"):
        jobs = (await queue.list_jobs(status=state, page=1, page_size=100))["items"]
        for job in jobs:
            label = job.get("execution_account") or "primary"
            for account in accounts:
                if label == ("primary" if account["index"] == 0 else f"account-{account['index']}"):
                    account["current_job"] = _queue_summary(job)
    return {"count": settings.pixiv_account_count, "accounts": accounts,
            "metrics_day_utc": datetime.now(timezone.utc).date().isoformat(),
            "metrics_scope": "recorded_attempts_since_upgrade"}


@router.get("/api/dashboard/remote-circuit")
async def remote_circuit():
    from app.core.pixiv_rate_limit import PixivRateLimiter
    return await PixivRateLimiter(get_redis()).status()


@router.post("/api/dashboard/remote-circuit/pause")
async def pause_remote_circuit():
    from app.core.pixiv_rate_limit import PixivRateLimiter
    limiter = PixivRateLimiter(get_redis())
    await limiter.pause()
    return await limiter.status()


@router.post("/api/dashboard/remote-circuit/resume")
async def resume_remote_circuit():
    from app.core.pixiv_rate_limit import PixivRateLimiter
    limiter = PixivRateLimiter(get_redis())
    await limiter.resume()
    return await limiter.status()


@router.get("/api/dashboard/queue-pressure")
async def archive_queue_pressure():
    return await ArchiveJobQueue(get_redis()).backpressure()


@router.post("/api/dashboard/queues/archive/recover-local")
async def recover_local_archive_jobs(limit: int = Query(50, ge=1, le=100),
                                     dry_run: bool = Query(True),
                                     cursor: str = Query("0", pattern=r"^[0-9]{1,20}$")):
    if int(cursor) >= 2**64:
        raise HTTPException(422, "Invalid Redis cursor")
    return await ArchiveJobQueue(get_redis()).recover_local_failures(
        limit=limit, dry_run=dry_run, cursor=int(cursor))


@router.get("/api/dashboard/storage-pressure")
async def archive_storage_pressure():
    from app.storage.local_storage import LocalStorage
    return await asyncio.to_thread(LocalStorage().space_status)


@router.get("/api/dashboard/resources")
async def resource_status_list(
    kind: Literal["author", "novel", "illust", "novel_series", "manga_series"] | None = None,
    state: Literal["suspected_missing", "long_unavailable", "restricted", "recovered"] | None = None,
    q: str | None = Query(None, max_length=128),
    scope: str | None = Query(None, max_length=64),
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
):
    from sqlalchemy import or_
    from app.models.work import ResourceStatus
    settings = get_settings()
    if not settings.resource_status_enabled:
        return {"enabled": False, "items": [], "counts": {}, "pagination": {"total": 0, "pages": 0}}
    R = ResourceStatus
    counts = dict((await session.execute(select(R.status, func.count()).group_by(R.status))).all())
    stmt = select(R)
    if kind:
        stmt = stmt.where(R.resource_type == kind)
    if state:
        stmt = stmt.where(R.status == state)
    if scope:
        stmt = stmt.where(R.scope == scope)
    if q:
        stmt = stmt.where(or_(R.resource_id == q, R.author_id == q,
            R.title.contains(q, autoescape=True), R.author_name.contains(q, autoescape=True)))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await session.execute(stmt.order_by(R.last_failed_at.desc(), R.resource_type, R.resource_id, R.scope)
            .offset((page-1)*page_size).limit(page_size))).scalars().all()
    uid = settings.pixiv_primary_user_id.strip()
    fields = ("resource_type", "resource_id", "scope", "status", "failure_count", "missing_count",
        "first_failed_at", "last_failed_at", "last_checked_at", "last_seen_at", "next_check_at",
        "last_queued_at", "last_error_type", "title", "author_id", "author_name",
        "source_ids", "series_refs", "archived")
    scopes = (await session.execute(select(R.scope).distinct().order_by(R.scope))).scalars().all()
    return {"enabled": True, "counts": counts, "scopes": scopes, "items": [
        {**{field: getattr(row, field) for field in fields},
         "can_recheck": bool(uid and uid.isdigit() and row.scope == "primary:" + uid
                             and row.status != "recovered")} for row in rows],
        "pagination": {"page": page, "page_size": page_size, "total": total,
                       "pages": (total + page_size - 1)//page_size}}


class ResourceRecheckRequest(BaseModel):
    resource_type: Literal["author", "novel", "illust", "novel_series", "manga_series"]
    resource_id: str = Field(pattern=r"^[1-9][0-9]{0,31}$")
    scope: str = Field(max_length=64)


class BulkResourceRecheckRequest(BaseModel):
    kind: Literal["author", "novel", "illust", "novel_series", "manga_series"] | None = None
    state: Literal["suspected_missing", "long_unavailable", "restricted"] | None = None
    scope: str | None = Field(None, max_length=64)
    q: str | None = Field(None, max_length=128)
    keys: list[ResourceRecheckRequest] | None = Field(None, max_length=1000)
    account_user_id: str | None = Field(None, pattern=r"^[1-9][0-9]{0,31}$")
    priority: Literal["normal", "manual"] = "normal"
    cursor: tuple[Literal["author", "novel", "illust", "novel_series", "manga_series"], str] | None = None
    limit: int = Field(200, ge=1, le=500)
    dry_run: bool = False


@router.get("/api/dashboard/resources/recheck/accounts")
async def resource_recheck_accounts():
    from app.services.resource_requeue import configured_accounts
    try:
        return {"accounts": configured_accounts()}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/dashboard/resources/recheck/bulk", status_code=202)
async def resource_recheck_bulk(body: BulkResourceRecheckRequest, session: AsyncSession = Depends(get_session)):
    from app.services.resource_requeue import resolve_account, requeue_page
    try:
        account = resolve_account(body.account_user_id)
        return await requeue_page(session, get_redis(), account=account, priority=body.priority,
            dry_run=body.dry_run, kind=body.kind, state=body.state, scope=body.scope, q=body.q,
            keys=[(k.resource_type, k.resource_id, k.scope) for k in body.keys] if body.keys is not None else None,
            cursor=body.cursor, limit=body.limit)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/dashboard/resources/recheck", status_code=202)
async def resource_status_recheck(body: ResourceRecheckRequest, session: AsyncSession = Depends(get_session)):
    from app.models.work import ResourceStatus, SyncSource, SyncSourceType, WorkType
    from app.services.resource_status import utcnow
    from app.services.sync_jobs import SyncJobQueue
    settings = get_settings()
    uid = settings.pixiv_primary_user_id.strip()
    if not settings.resource_status_enabled:
        raise HTTPException(409, "Resource status is disabled")
    if not uid.isdigit() or body.scope != "primary:" + uid:
        raise HTTPException(409, "Recheck requires the original configured primary identity")
    row = (await session.execute(select(ResourceStatus).filter_by(**body.model_dump()).with_for_update())).scalar_one_or_none()
    if row is None:
        raise HTTPException(404, "Resource observation not found")
    if row.status == "recovered":
        raise HTTPException(409, "Resource already recovered")
    if body.resource_type in {"novel", "illust"}:
        result = await ArchiveJobQueue(get_redis()).enqueue(
            WorkType(body.resource_type), int(body.resource_id), force_refresh=True,
            bookmark_if_missing=False, primary_user_id=uid, priority="manual",
            source_ids=row.source_ids or [], display_metadata={
                "title": row.title, "author_id": row.author_id, "author_name": row.author_name})
    else:
        source = (await session.execute(select(SyncSource).where(
            SyncSource.source_type == SyncSourceType(body.resource_type),
            SyncSource.remote_user_id == body.resource_id,
            SyncSource.enabled.is_(True),
        ).order_by(SyncSource.id).limit(1))).scalar_one_or_none()
        if source is None:
            raise HTTPException(409, "No enabled subscription for this resource")
        result = await SyncJobQueue(get_redis()).enqueue(source.id, full=False)
        source.next_run_at = utcnow()
    row.next_check_at = utcnow()
    row.last_queued_at = utcnow()
    await session.commit()
    return {"job_id": result["job_id"], "queued": True}


@router.get("/api/dashboard/archive-activity")
async def archive_activity():
    """Read lightweight rolling metrics without scanning archive queues or MySQL."""
    from app.services.archive_activity import activity_snapshot
    return await activity_snapshot(get_redis())
