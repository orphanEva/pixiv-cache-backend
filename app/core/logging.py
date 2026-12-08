from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.core.config import get_settings

request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
job_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("job_id", default="-")
source_id_ctx: contextvars.ContextVar[int | None] = contextvars.ContextVar("source_id", default=None)

def redact(message: str) -> str:
    """避免在日志中记录后端密钥、Pixiv Token/Cookie。"""
    settings = get_settings()
    account_secrets = [v for k,v in os.environ.items() if re.fullmatch(r'PIXIV_ACCOUNT_\d+_(REFRESH_TOKEN|COOKIE|ACCESS_TOKEN)', k)]
    for value in (settings.api_key, settings.pixiv_refresh_token, settings.pixiv_cookie,
                  settings.database_url, settings.redis_url, os.getenv("PIXIV_MCP_API_KEY", ""), *account_secrets):
        if value and len(value) >= 8:
            message = message.replace(value, "[REDACTED]")
    return message

class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "component": os.getenv("PIXIV_LOG_COMPONENT", record.name),
            "pid": record.process,
            "job_id": job_id_ctx.get(),
            "message": redact(record.getMessage()),
            "request_id": request_id_ctx.get(),
        }
        for key in (
            "pixiv_id", "work_type", "source", "version", "job_id",
            "series_id", "series_type", "kind", "queued", "count",
            "deduplicated", "error_type", "attempts", "status_code",
            "duration_ms", "method", "path", "consumer", "source_id", "source_type",
            "author_id", "parent_author_id", "author_depth", "relation", "pages",
            "discovered", "created_subscriptions", "complete", "skipped_fresh",
            "next_run_at", "daily_limit", "retry_in_seconds", "dead_reason",
            "reason", "full", "archive_jobs", "related_authors", "returncode",
            "service", "schema_version", "phase", "version_no", "source_ids", "execution_account", "http_status",
        ):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if source_id_ctx.get() is not None and "source_id" not in payload:
            payload["source_id"] = source_id_ctx.get()
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        # Redact before serialization, preserving valid JSON even for quotes or backslashes.
        def clean(value):
            if isinstance(value, str):
                return redact(value)
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items()}
            if isinstance(value, (list, tuple)):
                return [clean(v) for v in value]
            return value
        return json.dumps(clean(payload), ensure_ascii=False, default=str)

def configure_logging(level: int | None = None) -> None:
    settings = get_settings()
    if level is None:
        level = getattr(logging, settings.log_level.upper(), logging.INFO)
    fmt = JsonFormatter()
    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(fmt)
    handlers: list[logging.Handler] = [stdout]
    if settings.log_file:
        path = Path(settings.log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Multi-process deployments must use distinct log-file paths per process.
        file_handler = RotatingFileHandler(
            path, maxBytes=settings.log_max_bytes,
            backupCount=settings.log_backup_count, encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        handlers.append(file_handler)
    root = logging.getLogger()
    for old in root.handlers[:]:
        root.removeHandler(old)
        old.close()
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
