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
from app.services.v10_monitor import update


class ReclaimDeferred(Exception):pass


class CompressionService:
    def __init__(self, session_factory, queue, storage: TransparentStorage, *, admission=None, max_attempts=3, retry_delay_ms=60000, allow_reclaim=False):
        self.session_factory = session_factory
        self.queue = queue
        self.storage = storage
        self.admission=admission
        self.allow_reclaim=allow_reclaim
        self.audit_lock=asyncio.Lock()
        if not 1<=max_attempts<=10 or not 1<=retry_delay_ms<=3_600_000:
            raise ValueError('Invalid compression retry settings')
        self.max_attempts,self.retry_delay_ms=max_attempts,retry_delay_ms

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
        pending=await asyncio.to_thread(self.storage.pending_assets,[a for _,a in rows],reclaim=self.allow_reclaim)
        for file_id, asset in rows:
            if asset in pending:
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
        pending=await asyncio.to_thread(self.storage.pending_assets,[a for _,a in rows],reclaim=self.allow_reclaim)
        for file_id, asset in rows:
            if asset in pending:
                result = await self.queue.enqueue(file_id,backfill=True)
                if result=='full':
                    return {'next_cursor':cursor,'queued':accepted,'full':True,'end':False}
                accepted += result=='queued'
            cursor=file_id
        return {'next_cursor':cursor,'queued':accepted,'full':False,'end':len(rows)<limit}

    async def audit_batch(self,after_id=0,*,limit=16):
        if not 1<=limit<=32 or after_id<0:raise ValueError('Invalid audit cursor/limit')
        if self.audit_lock.locked():return {'busy':True,'next_cursor':after_id,'items':[]}
        async with self.audit_lock:
            rows=await self._load(self._select_assets().where(WorkVersionFile.id>after_id,
                WorkVersionFile.file_type=='image').order_by(WorkVersionFile.id).limit(limit))
            items=[]
            for fid,asset in rows:
                report=await asyncio.to_thread(self.storage.audit,asset)
                items.append(dict(file_id=fid,**report))
            return {'busy':False,'next_cursor':rows[-1][0] if rows else after_id,
                    'end':len(rows)<limit,'items':items}

    async def run_one(self):
        """Claim one file, renew lease while a blocking codec runs off-loop.

        Publish without deletion first. Explicitly enabled reclaim is a second
        locked transaction with a fresh lease, unchanged DB registration and
        durable payload/manifest verification. Failures retain the source
        unless deletion itself already committed.
        """
        claim = await self.queue.claim()
        if claim is None:
            return None
        update(phase="compression_lookup", file_id=claim.file_id)
        lost=False
        async def heartbeat():
            nonlocal lost
            try:
                while True:
                    await asyncio.sleep(self.queue.lease_ms / 3000)
                    if not await self.queue.renew(claim):
                        lost=True;return
            except Exception:
                lost=True
        async def guard_reclaim():
            if lost or not self.allow_reclaim or (await self.queue.status())['paused']:
                raise ReclaimDeferred('Reclaim not permitted')
            if await self.resolve(claim.file_id)!=asset:
                raise ReclaimDeferred('File registration changed')
            if not await self.queue.renew(claim):
                raise ReclaimDeferred('Lease lost')
        loop=asyncio.get_running_loop()
        def before_unlink():
            asyncio.run_coroutine_threadsafe(guard_reclaim(),loop).result(timeout=30)
        hb = asyncio.create_task(heartbeat())
        task = None
        try:
            asset = await self.resolve(claim.file_id)
            if asset is None:
                result = 'missing_registration'
            else:
                parts=asset.version_dir.parts
                update(phase="compressing", filename=Path(asset.file_path).name, bytes_original=asset.original_size,
                       work_type=asset.work_type, pixiv_id=parts[-3] if len(parts)>3 and parts[-2]=="versions" and parts[-3].isdigit() else None)
                existing=self.allow_reclaim and await asyncio.to_thread(self.storage.has_committed,asset)
                try:
                    if existing:
                        # Already-published payload needs no new archive staging.
                        # It can be reclaimed even when new conversions are gated.
                        task=asyncio.create_task(asyncio.to_thread(self.storage.reclaim,asset,before_unlink=before_unlink))
                        result=await asyncio.shield(task)
                    else:
                        reason=await self.admission(asset) if self.admission else None
                        if reason:
                            update(reason=reason)
                            return 'deferred' if await self.queue.defer(claim,delay_ms=self.retry_delay_ms,detail=reason) else 'lease_lost'
                        task=asyncio.create_task(asyncio.to_thread(self.storage.compress,asset,remove_original=False))
                        result=await asyncio.shield(task)
                        if self.allow_reclaim and result in ('compressed','already_compressed'):
                            task=asyncio.create_task(asyncio.to_thread(self.storage.reclaim,asset,before_unlink=before_unlink))
                            result=await asyncio.shield(task)
                except asyncio.CancelledError:
                    if task:await task
                    raise
            if asset is not None and result in ("compressed","already_compressed","reclaimed"):
                # The verified payload is named after the original file.
                try:
                    size=(asset.version_dir / (asset.file_path + ".jxl")).stat().st_size
                    update(bytes_compressed=size)
                except OSError:
                    pass
            if not await self.queue.finish(claim):
                return 'lease_lost'
            return result
        except ReclaimDeferred:
            update(reason="reclaim_deferred")
            return 'deferred' if await self.queue.defer(claim,delay_ms=self.retry_delay_ms,detail="reclaim_deferred") else 'lease_lost'
        except Exception as exc:
            update(phase="compression_error",reason=type(exc).__name__)
            # Originals remain intact if validation failed before deletion. Bound retries, hold failure IDs for
            # explicit inspection/retry without allowing them to vanish.
            held=claim.attempts+1>=self.max_attempts
            saved=await self.queue.defer(claim,delay_ms=min(86_400_000,self.retry_delay_ms*2**claim.attempts),
                                         failure=True,hold_reason=type(exc).__name__ if held else None,detail=type(exc).__name__)
            return ('held_failure' if held else 'deferred') if saved else 'lease_lost'
        finally:
            hb.cancel()
            await asyncio.gather(hb,return_exceptions=True)
