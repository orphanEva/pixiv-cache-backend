"""Connect the V10 archive file index to the independent compression queue.

This is an explicit service, not started by V9 or automatically on import.
Default conversion retains originals. V10 runtime must pass the verified
schema guard and enable its deletion policy explicitly after integration tests.
"""
from __future__ import annotations
import asyncio
from pathlib import Path
from sqlalchemy import select, func
from sqlalchemy.orm import aliased
from app.models.v10 import WorkVersion, WorkVersionFile
from app.repositories.v10_archive import ArchiveRepository
from app.storage.transparent_storage import Asset, TransparentStorage


class CompressionService:
    def __init__(self, session_factory, queue, storage: TransparentStorage):
        self.session_factory = session_factory
        self.queue = queue
        self.storage = storage

    def _select_assets(self):
        images = aliased(WorkVersionFile)
        image_count = (select(func.count()).select_from(images).where(
            images.version_id==WorkVersion.id,images.file_type=='image'
        ).correlate(WorkVersion).scalar_subquery())
        return (select(WorkVersionFile, WorkVersion, image_count)
                .join(WorkVersion, WorkVersion.id==WorkVersionFile.version_id))

    def _asset(self, row):
        f,v,image_count = row
        path = Path(v.storage_path)
        try:
            historical_type = path.relative_to(self.storage.root).parts[0]
        except (ValueError, IndexError):
            raise ValueError('Archive version outside storage root')
        return f.id, Asset(path, f.file_path, f.file_hash, f.file_size, historical_type, f.file_type, f.page_index, image_count)

    async def _load(self, statement):
        async with self.session_factory() as session:
            await ArchiveRepository(session).assert_schema()
            return [self._asset(row) for row in (await session.execute(statement)).all()]

    async def resolve(self, file_id: int):
        rows = await self._load(self._select_assets().where(WorkVersionFile.id==file_id))
        return rows[0][1] if rows else None

    async def enqueue_version(self, version_id: int):
        """Called after DB commit. A bounded backfill recovers missing tasks."""
        rows = await self._load(self._select_assets().where(WorkVersionFile.version_id==version_id,WorkVersionFile.file_type=='image',WorkVersionFile.page_index>0))
        accepted = 0
        for file_id, asset in rows:
            if asset.eligible:
                result = await self.queue.enqueue(file_id)
                if result=='full':
                    break
                accepted += result=='queued'
        return accepted

    async def backfill_batch(self, after_id=0, *, limit=128):
        """Bounded keyset scan, two SQL statements per batch including guard.
        The caller persists the returned cursor. A full queue does not advance
        past the rejected candidate; repeat passes can recover lost jobs.
        """
        if not 1<=limit<=1000 or after_id<0:
            raise ValueError('Invalid scan bounds')
        rows = await self._load(self._select_assets().where(WorkVersionFile.id>after_id,WorkVersionFile.file_type=='image',WorkVersionFile.page_index>0).order_by(WorkVersionFile.id).limit(limit))
        cursor, accepted = after_id, 0
        for file_id, asset in rows:
            if asset.eligible:
                result = await self.queue.enqueue(file_id,backfill=True)
                if result=='full':
                    return {'next_cursor':cursor,'queued':accepted,'full':True,'end':False}
                accepted += result=='queued'
            cursor=file_id
        return {'next_cursor':cursor,'queued':accepted,'full':False,'end':len(rows)<limit}

    async def run_one(self):
        """Claim one file, renew lease while a blocking codec runs off-loop.

        First-phase worker never deletes originals; later runtime integration
        must coordinate deletion with the V10 publish/access policies. On
        exception leave lease to expire; caller records failure and applies
        bounded retry/backoff before enabling continuous polling.
        """
        claim = await self.queue.claim()
        if claim is None:
            return None
        async def heartbeat():
            while True:
                await asyncio.sleep(self.queue.lease_ms / 3000)
                if not await self.queue.renew(claim):
                    return
        hb = asyncio.create_task(heartbeat())
        task = None
        try:
            asset = await self.resolve(claim.file_id)
            if asset is None:
                result = 'missing_registration'
            else:
                task = asyncio.create_task(asyncio.to_thread(self.storage.compress, asset, remove_original=False))
                try:
                    result = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
            if not await self.queue.finish(claim):
                return 'lease_lost'
            return result
        finally:
            hb.cancel()
            await asyncio.gather(hb,return_exceptions=True)
