"""Bulk re-enqueue of every ledger observation behind /api/dashboard/resources.

Mirrors POST /api/dashboard/resources/recheck for all rows at once:
novel/illust go back to the archive queue pinned to the configured primary
account; author and series resources go to the sync queue through their
enabled subscription. Default is a read-only dry run; pass --apply to
publish jobs. Resources that already have an active queue job are merged by
the queue dedupe instead of being duplicated.
"""
import argparse
import asyncio
from collections import Counter

from sqlalchemy import select

from app.core.config import get_settings
from app.core.redis_client import close_redis, get_redis
from app.db.session import SessionLocal, engine
from app.models.work import ResourceStatus, SyncSource, SyncSourceType, WorkType
from app.services.archive_jobs import ArchiveJobQueue
from app.services.resource_status import NEGATIVE_STATES, WORK_KINDS, utcnow
from app.services.sync_jobs import SyncJobQueue


async def main(apply, include_recovered, all_scopes, limit, priority, batch_size):
    settings = get_settings()
    if apply and not settings.resource_status_enabled:
        raise SystemExit("RESOURCE_STATUS_ENABLED is off; the resource ledger is read-only here")
    uid = settings.pixiv_primary_user_id.strip()
    primary_scope = "primary:" + uid if uid.isdigit() else None
    if not all_scopes and primary_scope is None:
        raise SystemExit("PIXIV_PRIMARY_USER_ID is unset; cannot select the primary scope")

    redis = get_redis()
    archive_queue = ArchiveJobQueue(redis)
    sync_queue = SyncJobQueue(redis)
    counts = Counter()
    try:
        async with SessionLocal() as session:
            stmt = (select(ResourceStatus.resource_type, ResourceStatus.resource_id, ResourceStatus.scope)
                    .order_by(ResourceStatus.resource_type, ResourceStatus.resource_id, ResourceStatus.scope))
            if not all_scopes:
                stmt = stmt.where(ResourceStatus.scope == primary_scope)
            if not include_recovered:
                stmt = stmt.where(ResourceStatus.status.in_(sorted(NEGATIVE_STATES)))
            if limit:
                stmt = stmt.limit(limit)
            keys = (await session.execute(stmt)).all()
            verb = "Enqueueing" if apply else "Would enqueue"
            cap = f" (capped at --limit {limit})" if limit else ""
            print(f"{verb} {len(keys)} ledger observation(s){cap}")
            for start in range(0, len(keys), batch_size):
                batch = keys[start:start + batch_size]
                if not apply:
                    for kind, _rid, _scope in batch:
                        counts[f"dry_run:{kind}"] += 1
                    continue
                now = utcnow()
                for kind, rid, scope in batch:
                    row = await session.get(ResourceStatus,
                                            {"resource_type": kind, "resource_id": rid, "scope": scope})
                    if row is None:
                        counts["gone"] += 1
                        continue
                    if not include_recovered and row.status not in NEGATIVE_STATES:
                        counts["skipped_state_changed"] += 1
                        continue
                    if kind in WORK_KINDS:
                        if primary_scope is None or scope != primary_scope:
                            # Never recheck work observed under another account with the primary identity.
                            counts[f"skipped_scope:{kind}"] += 1
                            continue
                        job = await archive_queue.enqueue(
                            WorkType(kind), int(rid), force_refresh=True,
                            bookmark_if_missing=False, primary_user_id=uid,
                            priority=priority, source_ids=row.source_ids or [],
                            display_metadata={"title": row.title, "author_id": row.author_id,
                                              "author_name": row.author_name})
                        counts["merged_existing_job" if job.get("deduplicated") else f"queued:{kind}"] += 1
                    else:
                        source = (await session.execute(select(SyncSource).where(
                            SyncSource.source_type == SyncSourceType(kind),
                            SyncSource.remote_user_id == rid,
                            SyncSource.enabled.is_(True),
                        ).order_by(SyncSource.id).limit(1))).scalar_one_or_none()
                        if source is None:
                            counts[f"skipped_no_subscription:{kind}"] += 1
                            continue
                        job = await sync_queue.enqueue(source.id, full=False)
                        source.next_run_at = now
                        counts["merged_existing_job" if job.get("deduplicated") else f"queued:{kind}"] += 1
                    row.next_check_at = now
                    row.last_queued_at = now
                await session.commit()
                print(f"  ... processed {min(start + batch_size, len(keys))}/{len(keys)}")
    finally:
        await close_redis()
        await engine.dispose()
    for key in sorted(counts):
        print(f"{key}: {counts[key]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true",
                        help="Publish queue jobs; default is a read-only dry run")
    parser.add_argument("--include-recovered", action="store_true",
                        help="Also re-enqueue rows whose status is 'recovered'")
    parser.add_argument("--all-scopes", action="store_true",
                        help="Ignore the primary-scope restriction (novel/illust outside the "
                             "primary scope are still skipped, never rechecked with another account)")
    parser.add_argument("--limit", type=int, default=0,
                        help="Process at most N observations (0 = unlimited)")
    parser.add_argument("--priority", choices=("manual", "normal"), default="manual",
                        help="Archive queue priority; 'manual' matches the single recheck endpoint")
    parser.add_argument("--batch-size", type=int, default=50,
                        help="Rows committed per batch")
    args = parser.parse_args()
    asyncio.run(main(args.apply, args.include_recovered, args.all_scopes,
                     args.limit, args.priority, args.batch_size))