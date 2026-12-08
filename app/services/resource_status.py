"""Account-scoped missing-resource evidence. No deletion or access grant."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import get_settings
from app.core.errors import PixivNotFoundError, PixivRestrictedError
from app.models.work import PixivWork, ResourceStatus, Series, SeriesMember, WorkType

KINDS = {"author", "novel", "illust", "novel_series", "manga_series"}
WORK_KINDS = {"novel", "illust"}
NEGATIVE_STATES = {"suspected_missing", "long_unavailable", "restricted"}


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def scope_for(client) -> str:
    # The SDK account is authenticated before workers process requests. For
    # Web observations this describes the configured execution context only.
    expected = getattr(client, "expected_user_id", None)
    actual = getattr(getattr(client, "api", None), "user_id", None)
    uid = str(actual or expected or "")
    if not uid.isdigit() or int(uid) <= 0 or (expected and str(expected) != uid):
        return "unknown"
    return ("auxiliary:" if getattr(client, "public_only", False) is True else "primary:") + uid


def source_target(source):
    kind = getattr(getattr(source, "source_type", None), "value", None)
    rid = str(getattr(source, "remote_user_id", ""))
    if kind in {"author", "novel_series", "manga_series"} and rid.isdigit() and int(rid) > 0:
        return kind, rid
    return None


def _key(kind, rid, scope):
    if kind not in KINDS or not str(rid).isdigit() or int(rid) <= 0:
        raise ValueError("Invalid resource identity")
    return {"resource_type": kind, "resource_id": str(rid), "scope": scope}


class ResourceCooldown(Exception):
    """Known negative observation in its own account scope, no remote call."""


class ResourceLedger:
    def __init__(self, session):
        self.session = session
        self.settings = get_settings()

    async def get(self, kind, rid, scope):
        return await self.session.get(ResourceStatus, _key(kind, rid, scope))

    async def failure(self, kind, rid, scope, exc, *, metadata=None, observed_at=None, historical=False):
        if not isinstance(exc, (PixivNotFoundError, PixivRestrictedError)):
            return None
        now = observed_at or utcnow()
        key = _key(kind, rid, scope)
        values = {**key, "status": "suspected_missing", "failure_count": 0, "missing_count": 0,
                  "first_failed_at": now, "last_failed_at": now, "last_checked_at": now, "archived": False}
        dialect = self.session.get_bind().dialect.name
        if dialect in {"mysql", "mariadb"}:
            stmt = mysql_insert(ResourceStatus).values(**values)
            await self.session.execute(stmt.on_duplicate_key_update(resource_id=ResourceStatus.resource_id))
        elif dialect == "sqlite":
            await self.session.execute(sqlite_insert(ResourceStatus).values(**values).on_conflict_do_nothing(
                index_elements=["resource_type", "resource_id", "scope"]))
        else:
            raise RuntimeError("Unsupported resource ledger dialect")
        row = (await self.session.execute(select(ResourceStatus).filter_by(**key)
               .with_for_update().execution_options(populate_existing=True))).scalar_one()
        # Old imported observations cannot overwrite newer live evidence.
        if row.failure_count and now < row.last_checked_at:
            await self.enrich(row, metadata or {})
            return row
        is_missing = isinstance(exc, PixivNotFoundError)
        previous_missing = row.status in {"suspected_missing", "long_unavailable"}
        same = previous_missing if is_missing else row.status == "restricted"
        # A batch of duplicate jobs is one observation interval, not proof of
        # repeated independent failures. Only spaced checks advance the count.
        def interval(missing_count):
            return (self.settings.resource_missing_first_seconds if missing_count == 1
                    else self.settings.resource_missing_second_seconds if missing_count == 2
                    else self.settings.resource_long_retry_seconds)
        # A manual check can set the due date to now; it cannot manufacture
        # another independently spaced failure observation.
        counted = row.last_counted_at or row.last_failed_at
        advance = (not row.failure_count or not same or
                   (not historical and now >= counted + timedelta(seconds=interval(row.missing_count))))
        if advance:
            row.failure_count = row.failure_count + 1 if same else 1
            row.missing_count = row.missing_count + 1 if is_missing and previous_missing else int(is_missing)
            row.status = ("long_unavailable" if row.missing_count >= 3 else "suspected_missing") if is_missing else "restricted"
            row.last_counted_at = now
        if not historical and scope != "unknown":
            row.next_check_at = (row.last_counted_at or counted) + timedelta(seconds=interval(row.missing_count))
        else:
            row.next_check_at = None
        row.first_failed_at = min(row.first_failed_at, now)
        row.last_failed_at = now
        row.last_checked_at = now
        row.last_error_type = type(exc).__name__
        await self.enrich(row, metadata or {})
        return row

    async def enrich(self, row, metadata):
        kind, rid = row.resource_type, row.resource_id
        for field, limit in (("title", 255), ("author_id", 32), ("author_name", 128)):
            value = metadata.get(field)
            if value:
                setattr(row, field, str(value)[:limit])
        ids = {int(v) for v in (row.source_ids or []) if str(v).isdigit()}
        ids.update(int(v) for v in metadata.get("source_ids", []) if str(v).isdigit() and int(v) > 0)
        row.source_ids = sorted(ids)
        if metadata.get("last_seen_at") is not None:
            row.last_seen_at = max(filter(None, (row.last_seen_at, metadata["last_seen_at"])))
        if kind in WORK_KINDS:
            work = await self.session.get(PixivWork, (kind, rid))
            if work is not None:
                row.archived = True
                row.title = work.title or row.title
                row.author_id = work.author_id or row.author_id
                row.author_name = work.author_name or row.author_name
                seen = work.last_checked_at if work.status.value == "active" else work.cached_at
                if seen is not None:
                    row.last_seen_at = max(filter(None, (row.last_seen_at, seen)))
            series_type = "novel" if kind == "novel" else "manga"
            refs = set(row.series_refs or [])
            if work is not None and work.series_id:
                refs.add(f"{work.series_type}:{work.series_id}")
            members = (await self.session.execute(select(SeriesMember.series_id).where(
                SeriesMember.series_type == series_type, SeriesMember.work_id == rid))).scalars()
            refs.update(f"{series_type}:{sid}" for sid in members)
            row.series_refs = sorted(refs)
        elif kind in {"novel_series", "manga_series"}:
            series = await self.session.get(Series, {"type": kind.split("_")[0], "id": rid})
            if series is not None:
                row.archived = True
                row.title = series.title or row.title
                row.author_id = series.author_id or row.author_id
                row.author_name = series.author_name or row.author_name
        elif kind == "author":
            row.author_id = rid
            work = (await self.session.execute(select(PixivWork.author_name).where(
                PixivWork.author_id == rid).order_by(PixivWork.cached_at.desc()).limit(1))).scalar_one_or_none()
            if work is not None:
                row.author_name = work or row.author_name
                row.archived = True

    async def recovered(self, kind, rid, scope, *, archived=False):
        # Only update an existing negative observation. Ordinary successful
        # archives do not create hundreds of thousands of ledger entries.
        now = utcnow()
        stmt = update(ResourceStatus).filter_by(**_key(kind, rid, scope)).where(
            ResourceStatus.status.in_(NEGATIVE_STATES)).values(
            status="recovered", failure_count=0, missing_count=0,
            last_checked_at=now, last_seen_at=now, next_check_at=None,
            last_queued_at=None, last_counted_at=None, last_error_type=None)
        if archived:
            stmt = stmt.values(archived=True)
        result = await self.session.execute(stmt)
        return bool(result.rowcount)

    async def cooldown_until(self, kind, rid, scope):
        if scope == "unknown":
            return None
        row = await self.get(kind, rid, scope)
        if row and row.status in NEGATIVE_STATES and row.next_check_at and row.next_check_at > utcnow():
            return row.next_check_at
        return None

    async def schedule_due_works(self, queue, scope):
        if not scope.startswith("primary:"):
            return 0
        uid = scope.split(":", 1)[1]
        if not uid.isdigit():
            return 0
        now = utcnow()
        rows = (await self.session.execute(select(ResourceStatus).where(
            ResourceStatus.scope == scope, ResourceStatus.resource_type.in_(WORK_KINDS),
            ResourceStatus.status.in_(NEGATIVE_STATES), ResourceStatus.next_check_at <= now,
            or_(ResourceStatus.last_queued_at.is_(None),
                ResourceStatus.last_queued_at <= now - timedelta(days=1)),
        ).order_by(ResourceStatus.next_check_at, ResourceStatus.resource_type, ResourceStatus.resource_id)
          .limit(self.settings.resource_recheck_batch_size).with_for_update(skip_locked=True))).scalars().all()
        for row in rows:
            await queue.enqueue(WorkType(row.resource_type), int(row.resource_id),
                force_refresh=True, bookmark_if_missing=False, primary_user_id=uid,
                source_ids=row.source_ids or [], display_metadata={
                    "title": row.title, "author_id": row.author_id, "author_name": row.author_name})
            row.last_queued_at = now
        await self.session.commit()
        return len(rows)
