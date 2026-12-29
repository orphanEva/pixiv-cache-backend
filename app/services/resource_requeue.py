"""Bounded, account-aware enqueue of negative ledger observations.

The ledger is evidence, not authorization. Routing uses the existing public-source
guard and the real executor updates only its own observation scope.
"""
from collections import Counter, defaultdict
import os

from sqlalchemy import or_, select, tuple_

from app.clients.account_client_pool import profiles
from app.core.config import get_settings
from app.core.maintenance import require_writer_alive
from app.models.work import PixivWork, ResourceStatus, SyncSource, SyncSourceType, WorkType
from app.services.archive_jobs import ArchiveJobQueue
from app.services.resource_status import NEGATIVE_STATES, WORK_KINDS, utcnow
from app.services.sync_jobs import SyncJobQueue
from app.workers.account_dispatch import public_sources


def configured_accounts():
    settings = get_settings()
    uid = settings.pixiv_primary_user_id.strip()
    result = []
    if uid.isdigit() and int(uid) > 0:
        result.append({"index": 0, "user_id": uid, "enabled": True})
    result.extend({"index": p.index, "user_id": p.user_id, "enabled": p.enabled}
                  for p in profiles(settings, os.environ))
    return result


def resolve_account(uid):
    if uid is None:
        return None
    for account in configured_accounts():
        if account["user_id"] == uid and account["enabled"]:
            return account["index"], uid
    raise ValueError("Selected account is not configured or enabled")


def observation_filters(*, kind=None, state=None, scope=None, q=None, keys=None, include_recovered=False):
    R = ResourceStatus
    filters = []
    if not include_recovered:
        filters.append(R.status.in_(sorted(NEGATIVE_STATES)))
    if kind:
        filters.append(R.resource_type == kind)
    if state:
        filters.append(R.status == state)
    if scope:
        filters.append(R.scope == scope)
    if q:
        filters.append(or_(R.resource_id == q, R.author_id == q,
                           R.title.contains(q, autoescape=True), R.author_name.contains(q, autoescape=True)))
    if keys is not None:
        filters.append(tuple_(R.resource_type, R.resource_id, R.scope).in_(keys))
    return filters


async def requeue_page(session, redis, *, account=None, priority="normal", dry_run=False,
                       kind=None, state=None, scope=None, q=None, keys=None, cursor=None,
                       limit=200, include_recovered=False):
    """Process a keyset page of unique resources, not an OFFSET page of observations."""
    if not 1 <= limit <= 500:
        raise ValueError("limit must be 1..500")
    if not dry_run and not get_settings().resource_status_enabled:
        raise ValueError("Resource status is disabled")
    R = ResourceStatus
    filters = observation_filters(kind=kind, state=state, scope=scope, q=q, keys=keys,
                                  include_recovered=include_recovered)
    group = select(R.resource_type, R.resource_id).where(*filters).distinct()
    if cursor:
        group = group.where(or_(R.resource_type > cursor[0],
                                 (R.resource_type == cursor[0]) & (R.resource_id > cursor[1])))
    pairs = [tuple(row) for row in (await session.execute(
        group.order_by(R.resource_type, R.resource_id).limit(limit + 1))).all()]
    more = len(pairs) > limit
    pairs = pairs[:limit]
    counts = Counter()
    if not pairs:
        return {"counts": {}, "next_cursor": None}
    rows = (await session.execute(select(R).where(*filters,
        tuple_(R.resource_type, R.resource_id).in_(pairs)).order_by(R.scope))).scalars().all()
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row.resource_type, row.resource_id)].append(row)
    counts["observations"] = len(rows)
    counts["resources"] = len(grouped)
    archive = ArchiveJobQueue(redis)
    sync = SyncJobQueue(redis)
    primary_uid = get_settings().pixiv_primary_user_id.strip()
    now = utcnow()
    # One bulk eligibility lookup per page; dispatch checks again before execution.
    all_source_ids = {int(sid) for row in rows for sid in (row.source_ids or [])}
    sources = {}
    if all_source_ids:
        sources = {s.id: s for s in (await session.execute(select(SyncSource).where(
            SyncSource.id.in_(all_source_ids)))).scalars()}
    work_pairs = [pair for pair in pairs if pair[0] in WORK_KINDS]
    archived = set()
    if work_pairs:
        archived = {tuple(r) for r in (await session.execute(select(PixivWork.work_kind, PixivWork.id)
                    .where(tuple_(PixivWork.work_kind, PixivWork.id).in_(work_pairs)))).all()}
    for (resource_type, rid), observations in grouped.items():
        if not rid.isdigit() or int(rid) <= 0:
            counts["skipped_invalid"] += 1
            continue
        if resource_type in WORK_KINDS:
            source_ids = sorted({int(sid) for row in observations for sid in (row.source_ids or [])})
            if account is not None and account[0] != 0:
                if ((resource_type, rid) in archived or
                        not public_sources([sources[s] for s in source_ids if s in sources], source_ids)):
                    counts["skipped_account_ineligible"] += 1
                    continue
            if dry_run:
                counts["would_queue"] += 1
                continue
            await require_writer_alive()
            job = await archive.enqueue(WorkType(resource_type), int(rid),
                force_refresh=True, bookmark_if_missing=False, source_ids=source_ids,
                display_metadata={field: next((getattr(row, field) for row in observations
                    if getattr(row, field)), "") for field in ("title", "author_id", "author_name")},
                priority=priority, recheck=True, recheck_account=account)
            if job.get("route_conflict"):
                counts["skipped_active_conflict"] += 1
                continue
        else:
            if account is not None and account[0] != 0:
                counts["skipped_account_ineligible"] += 1
                continue
            if resource_type not in {"author", "novel_series", "manga_series"}:
                counts["skipped_invalid"] += 1
                continue
            source = (await session.execute(select(SyncSource).where(
                SyncSource.source_type == SyncSourceType(resource_type),
                SyncSource.remote_user_id == rid, SyncSource.enabled.is_(True),
                or_(SyncSource.account_id.is_(None), SyncSource.account_id == primary_uid)
                ).order_by(SyncSource.id).limit(1))).scalar_one_or_none()
            if source is None:
                counts["skipped_no_subscription"] += 1
                continue
            if dry_run:
                counts["would_queue"] += 1
                continue
            await require_writer_alive()
            # Source sync uses the main account. Release only that scope's
            # local ledger cooldown; do not modify another account's evidence.
            primary = await session.get(R, (resource_type, rid, "primary:" + primary_uid))
            if primary is not None and primary.status in NEGATIVE_STATES:
                primary.next_check_at = now
                primary.last_queued_at = now
            source.next_run_at = now
            # Commit before publishing so a fast sync worker sees the release.
            await session.commit()
            job = await sync.enqueue(source.id, full=False)
        counts["merged" if job.get("deduplicated") else "queued"] += 1
        for row in observations:
            row.last_queued_at = now
    if not dry_run:
        await session.commit()
    return {"counts": dict(counts), "next_cursor": list(pairs[-1]) if more else None}
