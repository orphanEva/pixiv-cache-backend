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
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.redis_client import get_redis
from app.core.security import cache_read_allowed
from app.db.session import get_session
from app.models.work import PixivWork

router = APIRouter(tags=["dashboard"])
STATIC = Path(__file__).resolve().parents[1] / "web"
PUBLIC_ASSETS = frozenset({"/dashboard", "/dashboard/", "/dashboard/app.js", "/dashboard/style.css"})
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' blob:; media-src 'self' blob:; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
MODE_KEY = "pixiv:dashboard:ai:modes"
REQUEST_KEY = "pixiv:dashboard:ai:requests"
MAX_REQUESTS = 2000
Mode = Literal["manual", "automatic"]
Action = Literal["annotate", "audio"]


@router.get("/dashboard", include_in_schema=False)
@router.get("/dashboard/", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC / "index.html", media_type="text/html", headers=HEADERS)


@router.get("/dashboard/app.js", include_in_schema=False)
def dashboard_js():
    return FileResponse(STATIC / "app.js", media_type="text/javascript", headers=HEADERS)


@router.get("/dashboard/style.css", include_in_schema=False)
def dashboard_css():
    return FileResponse(STATIC / "style.css", media_type="text/css", headers=HEADERS)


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
              "discovered", "complete", "dead_reason")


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
