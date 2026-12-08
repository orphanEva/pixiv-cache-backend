"""Bounded rolling metrics emitted only after successful archive/file commits.

This is best-effort telemetry, not an accounting ledger. A metric failure must
not turn a durable archive into a failed job or trigger another remote request.
No titles, credentials, paths, or upstream response data are stored.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import uuid

logger = logging.getLogger(__name__)

KEY = "pixiv:dashboard:archive-activity:v1"
HISTORY_MINUTES = 15
WINDOW_MS = 60_000
RETENTION_MS = HISTORY_MINUTES * WINDOW_MS
MAX_EVENTS = 20_000
KINDS = ("novel", "illust", "manga", "ugoira")
METRICS = ("versions", "new_works", "updated_versions", "files",
           "image_files", "video_files", "preview_files", "size_bytes")

# Redis TIME is shared by API and workers, including workers on other machines.
# Bound both the age and maximum number of events. Idle keys expire.
_RECORD = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZADD', KEYS[1], 'NX', now, ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[2]))
local excess = redis.call('ZCARD', KEYS[1]) - tonumber(ARGV[3])
if excess > 0 then redis.call('ZREMRANGEBYRANK', KEYS[1], 0, excess - 1) end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]) + 60000)
return 1
"""


def empty_metrics():
    return dict.fromkeys(METRICS, 0)


async def _record(redis, event):
    try:
        await asyncio.wait_for(redis.eval(
            _RECORD, 1, KEY, json.dumps(event, sort_keys=True, separators=(",", ":")),
            RETENTION_MS, MAX_EVENTS), timeout=2)
    except Exception:
        # Redis telemetry is optional, even if the DB commit already succeeded.
        logger.warning("archive_activity_record_failed")


async def record_archive(redis, *, history_id: int, kind: str, version_no: int, assets: list[dict]):
    """One materialized, committed history version; count its registered files."""
    if kind not in KINDS:
        return
    counts = empty_metrics()
    counts.update(versions=1, new_works=int(version_no == 1),
                  updated_versions=int(version_no > 1), files=len(assets))
    for asset in assets:
        typ = asset.get("file_type", "novel_txt" if kind == "novel" else "image")
        counts["image_files"] += int(typ in {"image", "cover"})
        counts["video_files"] += int(typ in {"video", "ugoira_mp4"})
        counts["preview_files"] += int(typ == "ugoira_mp4")
        counts["size_bytes"] += max(0, int(asset.get("size_bytes") or 0))
    await _record(redis, {"id": f"version:{history_id}", "kind": kind, **counts})


async def record_preview(redis, *, size_bytes: int):
    """A separately generated/rebuilt MP4, not another archived work version."""
    counts = empty_metrics()
    counts.update(files=1, video_files=1, preview_files=1, size_bytes=max(0, int(size_bytes)))
    await _record(redis, {"id": f"preview:{uuid.uuid4().hex}", "kind": "ugoira", **counts})


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


async def activity_snapshot(redis):
    seconds, micros = await redis.time()
    now = int(seconds) * 1000 + int(micros) // 1000
    # Exact sliding windows, rather than a partially elapsed calendar minute.
    events = await redis.zrangebyscore(KEY, f"({now - RETENTION_MS}", now, withscores=True)
    buckets = [{"start_at": _iso(now - (i + 1) * WINDOW_MS),
                "end_at": _iso(now - i * WINDOW_MS),
                **empty_metrics(), "by_type": dict.fromkeys(KINDS, 0)}
               for i in range(HISTORY_MINUTES)]
    recent_types = {kind: empty_metrics() for kind in KINDS}
    for member, score in events:
        try:
            event = json.loads(member)
            kind = event["kind"]
            idx = int((now - score) // WINDOW_MS)
            if kind not in recent_types or not 0 <= idx < HISTORY_MINUTES:
                continue
            counts = {metric: max(0, int(event.get(metric, 0))) for metric in METRICS}
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        bucket = buckets[idx]
        for metric, count in counts.items():
            bucket[metric] += count
            if idx == 0:
                recent_types[kind][metric] += count
        bucket["by_type"][kind] += counts["versions"]
    return {"as_of": _iso(now), "window_seconds": 60, "history_minutes": HISTORY_MINUTES,
            "recent": {**{metric: buckets[0][metric] for metric in METRICS}, "by_type": recent_types},
            "history": list(reversed(buckets)), "event_count": len(events),
            "may_be_truncated": len(events) >= MAX_EVENTS,
            "scope": "observed_committed_archives_since_upgrade",
            "best_effort": True}
