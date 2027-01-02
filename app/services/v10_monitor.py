"""Bounded live telemetry for the single Uvicorn worker.

No credential, URL, exception text, SQL parameters or filesystem path is logged.
Monitoring is not a source of truth for queue ownership or admission.
"""
import asyncio
import json
import uuid
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from pathlib import Path
import time
import traceback

logger = logging.getLogger("app.v10.monitor")
HISTORY_KEY = "pixiv:v10:monitor:recent"
_current = ContextVar("v10_monitor", default=None)
_FIELDS = frozenset(("phase", "account_id", "subscription_id", "author_id", "pixiv_id",
                    "work_type", "title", "file_id", "filename", "page_done",
                    "page_total", "bytes_original", "bytes_compressed", "version_no", "reason"))


def configure_logging():
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def update(**fields):
    ctx = _current.get()
    if ctx is not None:
        monitor, worker = ctx
        monitor.update(worker, fields)


def error_details(exc):
    frames = traceback.extract_tb(exc.__traceback__)[-5:]
    result = {"error_type": type(exc).__name__,
              "location": " > ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)}
    # Numeric driver code only. SQL and exception arguments can contain secrets.
    args = getattr(getattr(exc, "orig", None), "args", ())
    if args and type(args[0]) is int:
        result["error_code"] = args[0]
    return result


class RuntimeMonitor:
    def __init__(self, history_limit=200):
        self.active = {}
        self.recent = deque(maxlen=history_limit)
        self.pending = deque(maxlen=history_limit)
        self.flush_lock = asyncio.Lock()
        self._errors = {}
        self.started_at = time.time()

    @contextmanager
    def scope(self, worker):
        token = _current.set((self, worker))
        try:
            yield
        finally:
            self.active.pop(worker, None)
            _current.reset(token)

    def update(self, worker, fields):
        row = self.active.setdefault(worker, {"worker": worker, "started_at": time.time()})
        for key, value in fields.items():
            if key not in _FIELDS:
                continue
            if value is None:
                row.pop(key, None)
            elif type(value) is int:
                row[key] = value
            elif isinstance(value, str):
                row[key] = value.replace("\r", " ").replace("\n", " ")[:200]
        row["updated_at"] = time.time()

    def finish(self, worker, result=None, exc=None):
        row = self.active.pop(worker, None)
        if row is None and exc is None:
            return
        row = dict(row or {"worker": worker, "started_at": time.time()})
        row["finished_at"] = time.time()
        row["elapsed_seconds"] = round(row["finished_at"] - row["started_at"], 3)
        outcome = getattr(result, "outcome", result)
        row["outcome"] = "error" if exc else outcome if isinstance(outcome, str) else "complete"
        reason = getattr(result, "reason", None)
        if isinstance(reason, str) and reason.isascii() and all(c.isalnum() or c == "_" for c in reason):
            row["reason"] = reason[:80]
        if exc:
            row.update(error_details(exc))
            signature = (row["error_type"], row["location"], row.get("error_code"))
            previous, last, suppressed = self._errors.get(worker, (None, 0, 0))
            now = time.monotonic()
            if signature == previous and now-last < 30:
                self._errors[worker] = (previous, last, suppressed+1)
                return
            row["suppressed"] = suppressed if signature == previous else 0
            self._errors[worker] = (signature, now, 0)
            logger.warning("worker=%s account=%s author=%s work=%s file=%s subscription=%s outcome=error type=%s code=%s at=%s suppressed=%s",
                           worker, row.get("account_id", "-"), row.get("author_id", "-"), row.get("pixiv_id", "-"), row.get("file_id", "-"), row.get("subscription_id", "-"),
                           row["error_type"], row.get("error_code", "-"),
                           row["location"], row["suppressed"])
        else:
            self._errors.pop(worker, None)
            logger.info("worker=%s account=%s author=%s work=%s file=%s subscription=%s outcome=%s reason=%s elapsed=%.3fs",
                        worker, row.get("account_id", "-"), row.get("author_id", "-"), row.get("pixiv_id", "-"),
                        row.get("file_id", "-"), row.get("subscription_id", "-"),
                        row["outcome"], row.get("reason", "-"), row["elapsed_seconds"])
        row["event_id"] = uuid.uuid4().hex
        self.recent.appendleft(row)
        self.pending.append(row)

    async def flush(self, redis):
        # History is best effort: never allow telemetry to fail a business job.
        if not self.pending or self.flush_lock.locked():
            return
        async with self.flush_lock:
            batch = list(self.pending)
            try:
                async with redis.pipeline(transaction=True) as pipe:
                    pipe.lpush(HISTORY_KEY, *(json.dumps(row, ensure_ascii=False) for row in batch))
                    pipe.ltrim(HISTORY_KEY, 0, self.recent.maxlen - 1)
                    pipe.expire(HISTORY_KEY, 86400)
                    await asyncio.wait_for(pipe.execute(), timeout=0.5)
            except Exception:
                return
            completed = {row["event_id"] for row in batch}
            self.pending = deque((row for row in self.pending if row["event_id"] not in completed),
                                 maxlen=self.recent.maxlen)

    async def history(self, redis):
        rows = list(self.recent)
        try:
            persisted = await asyncio.wait_for(redis.lrange(HISTORY_KEY, 0, self.recent.maxlen-1), timeout=0.5)
            rows.extend(json.loads(row) for row in persisted)
        except Exception:
            pass
        unique = {row["event_id"]:row for row in rows if isinstance(row,dict) and "event_id" in row}
        return sorted(unique.values(), key=lambda row:row["finished_at"], reverse=True)[:self.recent.maxlen]

    def snapshot(self):
        now = time.time()
        return {"started_at": self.started_at, "observed_at": now,
                "active": [dict(row, elapsed_seconds=round(now-row["started_at"], 3))
                           for row in self.active.values()],
                "recent": [dict(row) for row in self.recent]}
