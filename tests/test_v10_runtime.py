"""Integrated V10 loop tests: isolated SQLite, fake Redis, reversible codec."""
import asyncio
import hashlib
import os
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace

import fakeredis.aioredis
import httpx
import pytest
from PIL import Image
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.errors import ArchiveStorageError, PixivNotFoundError, PixivUnavailableError
from app.core.v10_disk_policy import DiskAdmissionPolicy, DiskDecision
from app.core.v10_mount import ArchiveMount
from app.models.v10 import V10Base, ResourceStatus, WorkVersionFile, SyncSubscription
from app.repositories.v10_archive import now
from app.repositories.v10_subscriptions import SubscriptionRepository
from app.schemas.pixiv import DiscoveryPage, DiscoveredWork
from app.models.work import WorkType
from app.services.v10_runtime import assemble_runtime, COMP_CURSOR
from app.v10_app import create_app
from test_v10_archive_service import Client, Materializer, snap
from test_v10_foundation import TestCodec

class RuntimeClient(Client):
    async def get_authenticated_user_id(self):
        return 10

    async def get_illust_snapshot(self, pixiv_id):
        s = await super().get_illust_snapshot(pixiv_id)
        s.pixiv_id = pixiv_id
        return s

    async def discover_author_illusts(self, uid, cursor):
        return DiscoveryPage(items=[DiscoveredWork(pixiv_id=42, author_id=int(uid),
                                       author_name='author', work_type=WorkType.ILLUST)])

class RuntimeMaterializer(Materializer):
    async def materialize(self, snapshot, number):
        path, files = await super().materialize(snapshot, number)
        out = BytesIO()
        Image.new('RGB', (128,128), 'blue').save(out, 'JPEG')
        data = out.getvalue() + b'\0'*50000
        for f in files:
            from pathlib import Path
            Path(f['local_path']).write_bytes(data)
            f.update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        return path, files

@pytest.fixture
async def system(tmp_path,request):
    secondary=getattr(request,"param",False)
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as c:
        await c.run_sync(V10Base.metadata.create_all)
        await c.execute(text('INSERT INTO schema_version(id,version) VALUES (1,10)'))
    sessions = async_sessionmaker(engine)
    redis = fakeredis.aioredis.FakeRedis()
    client = RuntimeClient()
    client.snapshot = snap()
    mount = next(p for p in (tmp_path,*tmp_path.parents) if os.path.ismount(p))
    materializer = RuntimeMaterializer(tmp_path)
    runtime = assemble_runtime(sessions=sessions,redis=redis,client=client,materializer=materializer,
            storage_root=tmp_path,mount_point=mount,main_account_id=10,deployment_id='test',
            codec=TestCodec(),disk_policy=DiskAdmissionPolicy(3,2,1,secondary_images_ready=secondary),
            allow_compression=True,allow_reclaim=secondary,poll_seconds=.02)
    async with sessions() as s:
        author=await SubscriptionRepository(s).observe_author(1,reason='related_follow' if secondary else 'direct_bookmark')
        author.include_novel=False
        await s.commit()
    await runtime.initialize()
    yield SimpleNamespace(r=runtime,client=client,sessions=sessions,redis=redis,root=tmp_path,
                          aq=runtime.archive_worker.queue,cq=runtime.compression.queue)
    await runtime.stop()
    await redis.aclose()
    await engine.dispose()

async def enqueue(s,wid=42):
    return await s.aq.enqueue(account_id=10,work_type='illust',pixiv_id=wid,author_id=1)

async def test_runtime_end_to_end(system):
    s=system
    app=create_app(s.r,api_key='a'*32,start_workers=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        assert (await c.get('/api/sync/status')).status_code==401
        c.headers['X-API-Key']='a'*32
        assert (await c.get('/api/sync/status')).json()['sync_paused']
        await s.r.start()
        await asyncio.sleep(.05)
        await s.r.stop()
        assert s.client.calls==0
        s.r.stop_event.clear()
        assert (await c.post('/api/sync/resume')).json()=={'paused':False}
        await s.r.sync_tick()
        assert (await s.aq.status())['queued']==1
        assert (await s.r.archive_tick()).outcome=='archived'
        assert s.client.calls==1
        assert (await s.cq.status())['normal']==2
        assert (await c.post('/api/sync/pause')).json()=={'paused':True}
        assert await s.r.archive_tick() is None
        assert await s.r.compression_tick() is None
        assert (await c.post('/api/compression/resume')).json()=={'paused':False}
        assert await s.r.compression_tick()=='compressed'
        assert await s.r.compression_tick()=='compressed'
        assert (await c.post('/api/sync/resume')).status_code==200
        assert await enqueue(s)=='queued'
        assert (await s.r.archive_tick()).outcome=='already_archived'
        assert s.client.calls==1
        async with s.sessions() as db:
            f=(await db.scalars(select(WorkVersionFile).where(WorkVersionFile.page_index==1))).one()
        data,mime=await s.r.library.media('illust',42,1,f.id)
        assert hashlib.sha256(data).hexdigest()==f.file_hash and mime=='image/jpeg'
        directory=s.root/'illust/42/versions/1'
        assert len(list(directory.glob('*.jpg')))==3
        assert len(list(directory.rglob('*.jxl')))==2

async def test_disk_defer_and_terminal_ledger(system,monkeypatch):
    s=system
    await s.r.set_sync_paused(False)
    s.r.archive_worker.delay_ms=10
    assert await enqueue(s)=='queued'
    with monkeypatch.context() as m:
        m.setattr(DiskAdmissionPolicy,'check',lambda *a,**k:DiskDecision(False,'disk_pause_all',0))
        r=await s.r.archive_tick()
        assert (r.outcome,r.reason)==('deferred','disk_pause_all')
        assert s.client.calls==0
        assert (await s.aq.status())['delayed']==1
    await asyncio.sleep(.03)
    s.client.error=PixivNotFoundError('test')
    assert (await s.r.archive_tick()).outcome=='recorded_failure'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert (row.scope,row.status,row.missing_count)==('primary:10','suspected_missing',1)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='cooldown'
    assert s.client.calls==1
    async with s.sessions() as db:
        await db.execute(update(ResourceStatus).values(next_check_at=now()-timedelta(seconds=1)))
        await db.commit()
    s.client.error=None
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert row.status=='recovered'

async def test_transient_retry_and_compression_hold(system,monkeypatch):
    s=system
    await s.r.set_sync_paused(False)
    s.r.archive_worker.max_attempts=2
    s.r.archive_worker.delay_ms=10
    s.client.error=PixivUnavailableError('test')
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='deferred'
    await asyncio.sleep(.03)
    assert (await s.r.archive_tick()).reason=='retry_exhausted'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert row.scope=='local:10'
    s.client.error=None
    assert await enqueue(s,43)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    await s.r.set_compression_paused(False)
    s.r.compression.max_attempts=2
    s.r.compression.retry_delay_ms=10
    def broken(*a,**k):raise ValueError('codec error')
    monkeypatch.setattr(s.r.compression.storage,'compress',broken)
    assert await s.r.compression_tick()=='deferred'
    assert await s.r.compression_tick()=='deferred'
    await asyncio.sleep(.03)
    assert await s.r.compression_tick()=='held_failure'
    assert (await s.cq.status())['failed']==1
    assert len(list((s.root/'illust/43/versions/1').glob('*.jpg')))==3

async def test_cursor_and_binding(system):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    await s.r.set_compression_paused(False)
    s.cq.max_pending=1
    # Initial normal queue has two jobs; finish both to exercise backfill pressure.
    while job:=await s.cq.claim():
        assert await s.cq.finish(job)
    result=await s.r.compression_backfill_tick()
    assert result['full'] and result['queued']==1
    assert await s.redis.get(COMP_CURSOR)
    job=await s.cq.claim()
    assert await s.cq.finish(job)
    result=await s.r.compression_backfill_tick()
    assert result['end'] and result['queued']==1
    s.r.deployment_id='other'
    with pytest.raises(RuntimeError,match='another deployment'):
        await s.r.initialize()

def test_mount_identity(tmp_path):
    mount=next(p for p in (tmp_path,*tmp_path.parents) if os.path.ismount(p))
    root=tmp_path/'archive'
    root.mkdir()
    guard=ArchiveMount.verify(root,mount)
    root.rename(tmp_path/'old')
    root.mkdir()
    with pytest.raises(ArchiveStorageError):guard.check()

async def test_auxiliary_public_routing_and_primary_fallback(system):
    from app.services.v10_auxiliary import AuxiliaryArchivePool
    from app.services.v10_archive import ArchiveService
    from app.core.errors import PrimaryArchiveRequired, PixivAuthenticationError
    s=system
    w=s.r.archive_worker
    helpers=[]
    for aid in range(11,15):
        helper=RuntimeClient()
        helper.public_only=True
        helper.snapshot=snap()
        async def identity(aid=aid):return aid
        helper.get_authenticated_user_id=identity
        archive=ArchiveService(s.sessions,s.redis,helper,RuntimeMaterializer(s.root),w.archive.storage,s.r.compression,primary=False)
        helpers.append((aid,archive))
    w.auxiliary=AuxiliaryArchivePool(helpers)
    await s.r.set_sync_paused(False)
    async def add(wid,public=True,recheck=False):
        return await s.aq.enqueue(account_id=10,work_type='illust',pixiv_id=wid,author_id=1,public_confirmed=public,recheck=recheck)
    for wid in range(42,46):
        assert await add(wid)=='queued'
        with s.r.monitor.scope("archive_0"):
            result=await s.r.archive_tick()
            assert result.outcome=='archived'
            assert s.r.monitor.snapshot()['active'][0]['account_id']==str(wid-31)
            s.r.monitor.finish('archive_0',result)
    assert [a.client.calls for _,a in helpers]==[1,1,1,1]
    assert s.client.calls==0
    assert await add(42)=='queued'
    assert (await s.r.archive_tick()).outcome=='already_archived'
    assert s.client.calls==0
    assert await add(46,public=False)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    assert s.client.calls==1
    helpers[0][1].client.error=PrimaryArchiveRequired('not public')
    assert await add(47)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    assert s.client.calls==2
    helpers[1][1].client.error=PixivAuthenticationError('bad token')
    assert await add(48)=='queued'
    assert (await s.r.archive_tick()).reason=='auxiliary_authentication_unavailable'
    assert not await s.r.control.paused()
    assert w.auxiliary.status()['auth_cooldown']==1
    assert await add(42,recheck=True)=='queued'
    assert (await s.r.archive_tick()).outcome=='unchanged'
    assert s.client.calls==2
    assert helpers[2][1].client.calls==2
    # A helper denial is confirmed by primary, never written directly to ledger.
    helpers[3][1].client.error=PixivNotFoundError('helper cannot see work')
    assert await add(43,recheck=True)=='queued'
    assert (await s.r.archive_tick()).outcome=='unchanged'
    assert s.client.calls==3
    assert await s.aq.enqueue(account_id=10,work_type='illust',pixiv_id=43,author_id=1,
                              recheck=True,manual_recheck=True)=='queued'
    assert (await s.r.archive_tick()).outcome=='unchanged'
    assert s.client.calls==4
    async with s.sessions() as db:
        assert not (await db.scalars(select(ResourceStatus))).all()

async def test_recheck_scheduler_and_manual_cooldown(system):
    from app.models.v10 import Work
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    async with s.sessions() as db:
        await db.execute(update(Work).values(last_checked_at=now()-timedelta(days=8)))
        await db.commit()
    result=await s.r.rechecks.dispatch()
    assert result['queued']==1
    s.client.error=PixivNotFoundError('test')
    assert (await s.r.archive_tick()).outcome=='recorded_failure'
    assert s.client.calls==2
    assert (await s.r.rechecks.dispatch())['queued']==0
    assert (await s.r.rechecks.dispatch(manual=True))['queued']==1
    assert (await s.r.archive_tick()).outcome=='recorded_failure'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert row.missing_count==1 # manual retry cannot inflate spaced failures
    s.client.error=None
    assert (await s.r.rechecks.dispatch(manual=True))['queued']==1
    assert (await s.r.archive_tick()).outcome=='unchanged'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert row.status=='recovered'
    assert (await s.r.rechecks.dispatch(manual=True))['queued']==0

async def test_pending_queue_recheck_upgrade(system):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert await s.aq.enqueue(account_id=10,work_type='illust',pixiv_id=42,author_id=1,recheck=True,manual_recheck=True)=='duplicate'
    job=await s.aq.claim()
    assert job.recheck and job.manual_recheck and job.pixiv_id==42
    assert await s.aq.finish(job)

def test_auxiliary_pool_parallel_slots():
    from app.services.v10_auxiliary import AuxiliaryArchivePool
    from types import SimpleNamespace
    pool=AuxiliaryArchivePool((i,SimpleNamespace(primary=False,client=SimpleNamespace(public_only=True))) for i in range(11,15))
    slots=[pool.acquire() for _ in range(4)]
    assert {s.account_id for s in slots}=={'11','12','13','14'}
    assert pool.acquire() is None
    pool.release(slots[0],auth_failed=True)
    assert pool.acquire() is None
    pool.release(slots[1])
    assert pool.acquire() is slots[1]

async def test_reclaim_worker_registration_and_historical_read(system,monkeypatch):
    from app.models.v10 import Work
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    await s.r.set_compression_paused(False)
    c=s.r.compression
    c.allow_reclaim=True
    c.retry_delay_ms=10
    root=s.root/'illust/42/versions/1'
    async with s.sessions() as db:
        f=(await db.scalars(select(WorkVersionFile).where(WorkVersionFile.page_index==1))).one()
        fid=f.id;orig_hash=f.file_hash;orig_size=f.file_size
    # Simulate a lost queue lease immediately before deletion. Candidate stays
    # committed, original remains, and a later claimant safely reclaims.
    async def no_renew(claim):return False
    with monkeypatch.context() as m:
        m.setattr(s.cq,'renew',no_renew)
        assert await s.r.compression_tick()=='deferred'
    assert (root/'1.jpg').exists()
    assert (root/'1.jpg.jxl').exists()
    await asyncio.sleep(.03)
    assert await s.r.compression_tick()=='reclaimed'
    assert await s.r.compression_tick()=='reclaimed'
    assert (root/'0.jpg').exists() and not (root/'1.jpg').exists() and not (root/'2.jpg').exists()
    async with s.sessions() as db:
        f=await db.get(WorkVersionFile,fid)
        assert (f.file_hash,f.file_size)==(orig_hash,orig_size)
        # Historical version has >2 pages even if current metadata changes.
        await db.execute(update(Work).values(page_count=1))
        await db.commit()
    raw,mime=await s.r.library.media('illust',42,1,fid)
    assert hashlib.sha256(raw).hexdigest()==orig_hash and mime=='image/jpeg'
    report=await c.audit_batch()
    assert {r['state'] for r in report['items']}=={'verified_raw','verified_compressed'}
    assert (await c.backfill_batch())['queued']==0


async def test_manual_local_requeue_repairs_and_preserves_ledger_scope(system,monkeypatch):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    path=s.root/'illust/42/versions/1/1.jpg'
    data=path.read_bytes()
    path.unlink()
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).reason=='local_repair_required'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert (row.scope,row.status,row.missing_count)==('local:10','local_repair_required',0)
        assert row.next_check_at>now()
    # A normal job respects cooldown. Explicit repair bypasses local cooldown,
    # not account, mount, pacing, or primary identity requirements.
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='cooldown'
    calls=[]
    async def candidate(snapshot,asset,destination):
        calls.append(asset.file_path);destination.write_bytes(data)
    monkeypatch.setattr(s.r.archive_worker.archive.materializer,'fetch_repair_candidate',candidate,raising=False)
    app=create_app(s.r,api_key='a'*32,start_workers=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        assert (await c.post('/api/resources/requeue?mode=local')).status_code==401
        c.headers['X-API-Key']='a'*32
        assert (await c.get('/api/resources?mode=local')).json()['items'][0]['scope']=='local:10'
        assert (await c.post('/api/resources/requeue?mode=local')).json()['queued']==1
        assert (await s.r.archive_tick()).outcome=='repaired'
        assert path.read_bytes()==data and calls==['1.jpg']
        assert (await c.get('/api/resources?mode=local')).json()['items']==[]
        assert (await c.post('/api/resources/repair/illust/123')).status_code==404
        assert (await c.post('/api/resources/repair/illust/42')).json()['outcome']=='queued'
        assert (await s.r.archive_tick()).outcome=='repaired'
    async with s.sessions() as db:
        row=(await db.scalars(select(ResourceStatus))).one()
        assert row.scope=='local:10' and row.status=='recovered'


async def test_repair_queue_upgrade_and_running_conflict(system):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    job=await s.aq.claim()
    args=dict(account_id=10,work_type='illust',pixiv_id=42,author_id=1,recheck=True,manual_recheck=True,repair=True)
    assert await s.aq.enqueue(**args)=='repair_busy'
    assert await s.aq.finish(job)
    assert await enqueue(s)=='queued'
    assert await s.aq.enqueue(**args)=='duplicate'
    job=await s.aq.claim()
    assert job.repair and job.recheck and job.manual_recheck
    assert await s.aq.finish(job)


async def test_repair_corrupt_compressed_entry_uses_verified_raw(system,monkeypatch):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    await s.r.set_compression_paused(False)
    assert await s.r.compression_tick()=='compressed'
    from pathlib import Path
    folder=s.root/'illust/42/versions/1'
    stored=next(folder.glob('*.jxl'))
    raw=Path(str(stored)[:-4])
    original=raw.read_bytes()
    stored.write_bytes(b'corrupted payload')
    async def unexpected(*args):pytest.fail('Remote download not needed')
    monkeypatch.setattr(s.r.archive_worker.archive.materializer,'fetch_repair_candidate',unexpected,raising=False)
    assert (await s.r.rechecks.repair_work('illust',42))['outcome']=='queued'
    assert (await s.r.archive_tick()).outcome=='repaired'
    assert raw.read_bytes()==original and stored.exists()
    from app.storage.transparent_storage import MANIFEST
    import json
    manifest=json.loads((folder/MANIFEST).read_text())
    assert raw.name not in manifest['files']


async def test_repair_reclaimed_corrupt_payload_exact_original(system,monkeypatch):
    s=system
    await s.r.set_sync_paused(False)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='archived'
    folder=s.root/'illust/42/versions/1'
    original=(folder/'1.jpg').read_bytes()
    await s.r.set_compression_paused(False)
    s.r.compression.allow_reclaim=True
    assert await s.r.compression_tick()=='reclaimed'
    assert not (folder/'1.jpg').exists()
    (folder/'1.jpg.jxl').write_bytes(b'broken')
    calls=[]
    async def candidate(snapshot,asset,destination):
        calls.append(asset.file_path);destination.write_bytes(original)
    monkeypatch.setattr(s.r.archive_worker.archive.materializer,'fetch_repair_candidate',candidate,raising=False)
    assert (await s.r.rechecks.repair_work('illust',42))['outcome']=='queued'
    assert (await s.r.archive_tick()).outcome=='repaired'
    assert calls==['1.jpg'] and (folder/'1.jpg').read_bytes()==original
    async with s.sessions() as db:
        from app.models.v10 import WorkVersion
        assert len((await db.scalars(select(WorkVersion))).all())==1

@pytest.mark.parametrize('system',[True],indirect=True)
async def test_secondary_worker_requires_verified_and_resumed_compression(system):
    s=system
    await s.r.set_sync_paused(False)
    s.r.archive_worker.delay_ms=1
    assert (await s.r.status())['secondary_images_reason']=='secondary_images_not_ready'
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).reason=='secondary_images_not_ready'
    assert s.client.calls==0
    s.r.secondary_gate.mark_verified()  # simulated successful startup probe
    await asyncio.sleep(.02)
    assert (await s.r.status())['secondary_images_reason']=='secondary_compression_paused'
    assert (await s.r.archive_tick()).reason=='secondary_compression_paused'
    assert s.client.calls==0
    await asyncio.sleep(.02)
    await s.r.set_compression_paused(False)
    assert (await s.r.status())['secondary_images_ready']
    assert (await s.r.archive_tick()).outcome=='archived'
    assert s.client.calls==1
    await s.r.set_compression_paused(True)
    assert await enqueue(s)=='queued'
    assert (await s.r.archive_tick()).outcome=='already_archived'
    assert s.client.calls==1


async def test_author_preferences_api_is_local_and_serialized(system):
    from app.core.redis_lock import RenewingRedisLock
    from app.models.v10 import Author
    s=system
    app=create_app(s.r,api_key='a'*32,start_workers=False)
    async with s.sessions() as db:
        sub=await SubscriptionRepository(db).observe_author(20,reason='related_bookmark')
        sid=sub.id
        sub.scan_state_json={'cursor':'old'}
        sub.frontier_json={'history':'old'}
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        path='/api/sync/authors/20'
        assert (await c.get(path)).status_code==401
        c.headers['X-API-Key']='a'*32
        result=(await c.get(path)).json()
        assert result['subscriptions']==[dict(restrict_mode='public',enabled=False,
            include_novel=True,include_illust=False,editable=True,related_discovery_state='not_requested')]
        for invalid in ({},{'enabled':None},{'enabled':'true'},{'related_discovery_state':'pending'}):
            assert (await c.patch(path+'/public',json=invalid)).status_code==422
        lease=RenewingRedisLock(s.redis,f'pixiv:v10:subscription:{sid}',ttl_seconds=30,wait_seconds=0)
        assert await lease.acquire()
        try:
            assert (await c.patch(path+'/public',json={'enabled':True})).status_code==409
        finally:
            await lease.release()
        result=await c.patch(path+'/public',json={'enabled':True,'include_illust':True})
        assert result.status_code==200 and result.json()['enabled'] and result.json()['include_illust']
        assert (await c.get('/api/sync/authors/999')).status_code==404
        assert (await c.patch('/api/sync/authors/999/public',json={'enabled':True})).status_code==404
        assert (await c.get('/api/sync/authors/not-a-number')).status_code==422
        assert (await c.patch(path+'/private',json={'enabled':True})).status_code==409
        async with s.sessions() as db:
            row=await db.get(SyncSubscription,sid)
            assert row.scan_state_json is None and row.frontier_json is None
            assert row.next_run_at is not None and row.related_discovery_state=='not_requested'
            assert (await db.get(Author,'20')).discovery_type=='related_bookmark'
            row.scan_state_json={'cursor':'keep'}
            await db.commit()
        assert (await c.patch(path+'/public',json={'enabled':True})).status_code==200
        async with s.sessions() as db:
            assert (await db.get(SyncSubscription,sid)).scan_state_json=={'cursor':'keep'}
        assert (await c.patch(path+'/public',json={'enabled':False})).status_code==200
        async with s.sessions() as db:
            row=await db.get(SyncSubscription,sid)
            assert not row.enabled and row.next_run_at is None
            row.account_id='999'
            await db.commit()
        assert not (await c.get(path)).json()['subscriptions'][0]['editable']
        assert (await c.patch(path+'/public',json={'enabled':True})).status_code==409
        # Existing archived authors without a subscription get a local public
        # subscription only; no remote author discovery or fabricated follow.
        async with s.sessions() as db:
            from app.repositories.v10_archive import ArchiveRepository
            await ArchiveRepository(db).author(21,name='legacy')
            await db.commit()
        assert (await c.get('/api/sync/authors/21')).json()['subscriptions']==[]
        assert (await c.patch('/api/sync/authors/21/public',json={'enabled':True})).json()['include_illust'] is False
        async with s.sessions() as db:
            a=await db.get(Author,'21')
            row=await SubscriptionRepository(db).author_subscription(21)
            assert a.discovery_type=='legacy_unknown' and row.related_discovery_state=='not_requested'
        assert await s.r.control.paused()
        assert s.client.calls==0 and (await s.aq.status())['queued']==0

async def test_monitor_requires_auth_and_reports_actual_account_fields(system):
    s=system
    app=create_app(s.r,api_key='a'*32,start_workers=False)
    from app.services.v10_monitor import update as progress
    with s.r.monitor.scope("archive_1"):
        progress(phase="downloading",account_id="10",pixiv_id="42",page_done=1,page_total=3)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            assert (await c.get('/api/monitor')).status_code==401
            c.headers['X-API-Key']='a'*32
            response=await c.get('/api/monitor')
            assert response.status_code==200
            data=response.json()
            assert data['accounts'][0]['account_id']=='10'
            assert data['accounts'][0]['tasks'][0]['pixiv_id']=='42'
            assert data['archive']['running']==[]
            assert (await c.get('/api/monitor?limit=101')).status_code==422


async def test_profile_backfill_recovers_from_legacy_zero_cursor(system):
    import json
    from unittest.mock import AsyncMock
    from app.models.v10 import Author
    from app.repositories.v10_archive import ArchiveRepository
    from app.schemas.pixiv import AuthorProfile
    from app.services.v10_runtime import PROFILE_CURSOR
    from app.services.v10_author_profile import AuthorProfileService
    from app.storage.v10_avatar import AvatarStorage

    system.r.profiles=AuthorProfileService(system.sessions,system.redis,system.client,
                                           AvatarStorage(system.root),main_account_id=10)
    async with system.sessions() as s:
        for aid in ('0','0002','11'):
            await ArchiveRepository(s).author(aid)
        await s.commit()
    await system.r.control.set_paused(False)
    await system.redis.set(PROFILE_CURSOR,json.dumps({'cursor':'0','next_pass':0}))
    fetch=AsyncMock(return_value=AuthorProfile(pixiv_id=1,name='valid',description='bio'))
    system.client.get_author_profile=fetch
    assert (await system.r.profile_backfill_tick()).outcome=='skipped_invalid_author_id'
    fetch.assert_not_awaited()
    assert json.loads(await system.redis.get(PROFILE_CURSOR))['cursor']=='0002'
    assert (await system.r.profile_backfill_tick()).outcome=='updated'
    fetch.assert_awaited_once_with(1)
    assert json.loads(await system.redis.get(PROFILE_CURSOR))['cursor']=='1'
    async with system.sessions() as s:
        assert (await s.get(Author,'1')).description=='bio'
        assert await s.get(Author,'0') is not None
        assert await s.get(Author,'0002') is not None


async def test_scheduler_hands_public_job_to_consumer(system,monkeypatch):
    from app.queues.v10_public_tasks import PublicTaskQueue
    s=system
    s.r.public_tasks=PublicTaskQueue(s.redis)
    await s.r.set_sync_paused(False)
    calls=[]
    async def due(limit):return [1,2]
    async def classify(sid):return 'public' if sid==1 else 'primary'
    async def step(sid,role=None):
        calls.append((sid,role))
        return SimpleNamespace(outcome='page')
    monkeypatch.setattr(s.r.sync,'due',due)
    monkeypatch.setattr(s.r.sync,'classify',classify)
    monkeypatch.setattr(s.r.sync,'step',step)
    assert await s.r.sync_tick()==2
    assert calls==[(2,'primary')]
    assert not s.r.producer_idle
    assert (await s.r.public_tasks.status())['queued']==1
    assert (await s.r.public_tick()).outcome=='page'
    assert calls==[(2,'primary'),(1,'public')]
    assert (await s.r.public_tasks.status())['queued']==0
    async def empty(limit):return []
    monkeypatch.setattr(s.r.sync,'due',empty)
    await s.r.sync_tick()
    assert s.r.producer_idle
