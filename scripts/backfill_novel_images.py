"""Preview or enqueue a bounded batch of archived novels with missing inline images."""
import argparse
import asyncio
from pathlib import Path

from sqlalchemy import or_, select

from app.clients.novel_images import references, image_stem
from app.core.maintenance import MaintenanceWriter
from app.core.redis_client import close_redis, get_redis
from app.db.session import SessionLocal, engine
from app.models.work import CurrentFile, PixivWork, WorkStatus, WorkType
from app.services.archive_jobs import ArchiveJobQueue


async def main(args):
    try:
        async with SessionLocal() as session:
            rows = (await session.execute(select(PixivWork.id, PixivWork.novel_content)
                .where(PixivWork.work_kind == "novel", PixivWork.status == WorkStatus.ACTIVE,
                    PixivWork.id > args.after_id,
                    or_(PixivWork.novel_content.contains("[uploadedimage:"),
                        PixivWork.novel_content.contains("[pixivimage:")))
                .order_by(PixivWork.id).limit(args.limit))).all()
            files = (await session.execute(select(CurrentFile.work_id, CurrentFile.local_path)
                .where(CurrentFile.work_kind == "novel", CurrentFile.file_type == "image",
                       CurrentFile.work_id.in_([row.id for row in rows])))).all() if rows else []
        names = {}
        for work_id, path in files:
            names.setdefault(work_id, set()).add(Path(path).stem)
        missing = []
        for work_id, body in rows:
            expected = {image_stem(*ref) for ref in references(body or "")}
            if expected - names.get(work_id, set()):
                missing.append(work_id)
        print(f"Scanned {len(rows)} novels; {len(missing)} have missing inline references.")
        if args.apply and missing:
            redis = get_redis()
            async with MaintenanceWriter(redis):
                queue = ArchiveJobQueue(redis)
                for work_id in missing:
                    await queue.enqueue(WorkType.NOVEL, int(work_id),
                        force_refresh=True, bookmark_if_missing=False, priority="normal")
            print(f"Submitted {len(missing)} novels (existing active jobs may be deduplicated).")
        else:
            print("Read-only preview. Use --apply to enqueue; no remote requests were made.")
        if rows:
            print(f"Next cursor: --after-id {rows[-1].id} (lexicographic ID order)")
        else:
            print("End of scan.")
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--after-id", default="")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000 or (args.after_id and not args.after_id.isdigit()):
        parser.error("--limit must be 1..1000 and --after-id must be numeric")
    asyncio.run(main(args))
