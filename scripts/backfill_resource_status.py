"""Import retained archive DLQ evidence only. No remote requests or queue changes."""
import argparse
import asyncio
from datetime import datetime, timezone

from app.core.config import get_settings
from app.core.errors import PixivNotFoundError, PixivRestrictedError
from app.core.maintenance import MaintenanceWriter
from app.core.redis_client import close_redis, get_redis
from app.db.session import SessionLocal, engine
from app.services.archive_jobs import ArchiveJobQueue
from app.services.resource_status import ResourceLedger, utcnow


async def main(apply):
    redis = get_redis()
    queue = ArchiveJobQueue(redis)
    errors = {"PixivNotFoundError": PixivNotFoundError, "PixivRestrictedError": PixivRestrictedError}
    count = 0
    start = "-"
    try:
        if apply and not get_settings().resource_status_enabled:
            raise SystemExit("Enable RESOURCE_STATUS_ENABLED after applying the manual schema extension")
        while True:
            events = await redis.xrange(queue.dead_stream, min=start, max="+", count=200)
            if not events:
                break
            candidates = []
            for message_id, event in events:
                if event.get("error_type") not in errors or event.get("kind") not in {"novel", "illust"}:
                    continue
                wid = str(event.get("pixiv_id") or "")
                if not wid.isdigit() or int(wid) <= 0:
                    continue
                job = await queue.get(event["job_id"]) if event.get("job_id") else None
                try:
                    at = datetime.fromisoformat(event["dead_at"]).astimezone(timezone.utc).replace(tzinfo=None)
                except (ValueError, KeyError):
                    at = utcnow()
                candidates.append((event, job or {}, at))
            count += len(candidates)
            if apply and candidates:
                async with MaintenanceWriter(redis), SessionLocal() as session:
                    ledger = ResourceLedger(session)
                    for event, job, at in candidates:
                        await ledger.failure(event["kind"], event["pixiv_id"], "legacy:unknown",
                            errors[event["error_type"]]("historical observation"),
                            historical=True, observed_at=at, metadata={
                                "title": job.get("display_title"), "author_id": job.get("display_author_id"),
                                "author_name": job.get("display_author_name"), "source_ids": job.get("source_ids") or []})
                    await session.commit()
            start = "(" + events[-1][0]
        print(f"{'Imported' if apply else 'Would import'} {count} retained 404/403 observations (not unique resources).")
        print("Historical identity is unknown; no automatic recheck or suppression.")
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Persist observations; default is read-only preview")
    asyncio.run(main(parser.parse_args().apply))
