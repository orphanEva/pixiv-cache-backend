from pathlib import Path

import fakeredis.aioredis
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.errors import PixivAuthenticationError
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.models.v10 import V10Base, Author, SyncSubscription
from app.models.work import WorkType
from app.queues.v10_archive_dispatch import ArchiveDispatchQueue, SyncControl
from app.repositories.v10_subscriptions import SubscriptionRepository
from app.schemas.pixiv import DiscoveredWork, DiscoveryPage
from app.services.v10_sync import SyncService


def item(wid, author, kind=WorkType.NOVEL):
    return DiscoveredWork(pixiv_id=wid, author_id=author, author_name=f'author-{author}', work_type=kind)


class Client:
    public_only = False
    account = 10
    def __init__(self):
        self.calls = []
        self.related_pages = {0: ([20, 30], {'offset': 2}), 2: ([40], None)}
        self.followed = [20]
        self.bookmarks = [item(101, 99)]
        self.own = [item(100, 20)]
        self.pause_on = None
    async def get_authenticated_user_id(self):
        return self.account
    async def discover_followed_authors(self, uid, restrict, cursor):
        self.calls.append(('following',uid,restrict,cursor))
        return self.followed, None
    async def discover_author_following(self, uid, cursor):
        self.calls.append(('related',uid,cursor))
        if self.pause_on:
            await self.pause_on()
        return self.related_pages[(cursor or {}).get('offset',0)]
    async def discover_author_novels(self, uid, cursor):
        self.calls.append(('own_novel',uid,cursor))
        return DiscoveryPage(items=self.own)
    async def discover_author_illusts(self, uid, cursor):
        self.calls.append(('own_illust',uid,cursor))
        return DiscoveryPage(items=[item(100,uid,WorkType.ILLUST)])
    async def discover_bookmark_novels(self, uid, restrict, cursor):
        self.calls.append(('bookmark_novel',uid,restrict,cursor))
        return DiscoveryPage(items=self.bookmarks)
    async def discover_bookmark_illusts(self, uid, restrict, cursor):
        self.calls.append(('bookmark_illust',uid,restrict,cursor))
        return DiscoveryPage(items=[])


@pytest.fixture
async def sys(tmp_path):
    from types import SimpleNamespace
    e = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with e.begin() as conn:
        await conn.run_sync(V10Base.metadata.create_all)
        await conn.execute(text('insert into schema_version(id,version) values (1,10)'))
    sessions = async_sessionmaker(e)
    redis = fakeredis.aioredis.FakeRedis()
    client = Client()
    queue = ArchiveDispatchQueue(redis)
    policy = DiskAdmissionPolicy(secondary_image_min_free_bytes=3, all_image_min_free_bytes=2,
                                 all_archive_min_free_bytes=1, secondary_images_ready=True)
    service = SyncService(sessions, redis, client, queue, main_account_id=10, archive_root=tmp_path, disk_policy=policy)
    yield SimpleNamespace(service=service, sessions=sessions, client=client, redis=redis, queue=queue,
                         control=SyncControl(redis), policy=policy)
    await redis.aclose()
    await e.dispose()


async def sub(sys, kind='followed_authors', *, target='self', restrict='public'):
    async with sys.sessions() as s:
        r=SyncSubscription(type=kind,target_id=target,restrict_mode=restrict)
        s.add(r)
        await s.flush()
        sid=r.id
        await s.commit()
        return sid


async def author(sys, aid, reason):
    async with sys.sessions() as s:
        row=await SubscriptionRepository(s).observe_author(aid,reason=reason,main_follow=reason=='direct_follow')
        sid=row.id
        await s.commit()
        return sid


async def read(sys,sid):
    async with sys.sessions() as s:
        return await s.get(SyncSubscription,sid)


async def subscribe_ids(sys):
    async with sys.sessions() as s:
        return dict((await s.execute(select(SyncSubscription.target_id,SyncSubscription.id).where(SyncSubscription.type=='author'))).all())


async def test_primary_discovery_one_time_and_pause_resume(sys):
    source=await sub(sys)
    assert (await sys.service.step(source)).outcome=='paused'
    assert not sys.client.calls
    await sys.control.set_paused(False)
    assert (await sys.service.step(source)).lane=='following'
    ids=await subscribe_ids(sys)
    parent=ids['20']
    assert (await read(sys,parent)).related_discovery_state=='pending'
    assert (await sys.service.step(parent)).lane=='related_following'
    progress=(await read(sys,parent)).scan_state_json
    assert progress['lanes']['related_following']['cursor']=={'offset':2}
    await sys.control.set_paused(True)
    assert (await sys.service.step(parent)).outcome=='paused'
    assert (await read(sys,parent)).scan_state_json==progress
    assert await sys.queue.claim() is None
    await sys.control.set_paused(False)
    for _ in range(7):
        if (await read(sys,parent)).related_discovery_state=='completed':
            break
        await sys.service.step(parent)
    assert (await read(sys,parent)).related_discovery_state=='completed'
    ids=await subscribe_ids(sys)
    assert (await read(sys,ids['30'])).related_discovery_state=='not_requested'
    assert (await read(sys,ids['40'])).include_illust
    # Explicit follow after indirect discovery prompts exactly one expansion.
    sys.client.followed=[20,30]
    await sys.service.step(source)
    assert (await read(sys,ids['30'])).related_discovery_state=='pending'
    assert (await read(sys,parent)).related_discovery_state=='completed'


async def test_author_bookmarks_disabled_and_no_recursive_exploration(sys):
    parent=await author(sys,20,'direct_follow')
    # Simulate prior successful expansion; only direct-follow authors' public
    # bookmark works are saved, not recursively explored.
    async with sys.sessions() as s:
        assert await SubscriptionRepository(s).complete_discovery(parent)
        await s.commit()
    await sys.control.set_paused(False)
    for _ in range(4):
        await sys.service.step(parent)
    ids=await subscribe_ids(sys)
    related=await read(sys,ids['99'])
    assert not related.enabled and related.related_discovery_state=='not_requested'
    jobs=[]
    while claim:=await sys.queue.claim():
        jobs.append((claim.kind,claim.pixiv_id,claim.author_id))
        assert await sys.queue.finish(claim)
    assert ('novel',101,'99') in jobs
    assert ('novel',100,'20') in jobs and ('illust',100,'20') in jobs
    indirect=await author(sys,30,'related_follow')
    sys.client.own=[item(200,30)]
    sys.client.calls.clear()
    for _ in range(2):
        await sys.service.step(indirect)
    assert {c[0] for c in sys.client.calls}=={'own_novel','own_illust'}


async def test_main_bookmark_creates_subscription_but_no_exploration(sys):
    source=await sub(sys,'bookmarks',restrict='private')
    await sys.control.set_paused(False)
    assert (await sys.service.step(source)).lane=='bookmark_novel'
    ids=await subscribe_ids(sys)
    r=await read(sys,ids['99'])
    assert r.enabled and r.related_discovery_state=='not_requested'
    assert ('bookmark_novel',10,'private',None) in sys.client.calls
    async with sys.sessions() as s:
        assert (await s.get(Author,'99')).discovery_type=='direct_bookmark'


async def test_backpressure_and_replay_no_cursor_loss(sys):
    source=await sub(sys,'bookmarks')
    await sys.control.set_paused(False)
    sys.queue.max_pending=1
    sys.client.bookmarks=[item(101,99),item(102,99)]
    result=await sys.service.step(source)
    assert (result.outcome,result.reason,result.count)==('deferred','full',1)
    partial=(await read(sys,source)).scan_state_json['lanes']['bookmark_novel']
    assert partial['cursor'] is None and partial['accepted']==['novel:101']
    claim=await sys.queue.claim()
    assert claim.pixiv_id==101
    # A claimed job is still counted in capacity and dedup.
    assert await sys.queue.enqueue(account_id=10,work_type='novel',pixiv_id=101,author_id=99)=='duplicate'
    assert await sys.queue.finish(claim)
    # Keep capacity at ONE: previously completed prefix must not be resubmitted.
    for _ in range(3):
        result=await sys.service.step(source)
        if (await read(sys,source)).scan_state_json is None:
            break
    assert (await read(sys,source)).last_success_at is not None
    assert (await sys.queue.status())['queued']==1
    assert (await sys.queue.claim()).pixiv_id==102


async def test_disk_gate_does_not_starve_novel_lane(sys):
    aid=await author(sys,30,'related_follow')
    await sys.control.set_paused(False)
    sys.client.own=[item(200,30)]
    sys.service.disk=DiskAdmissionPolicy(secondary_image_min_free_bytes=3,all_image_min_free_bytes=2,
                                        all_archive_min_free_bytes=1)
    assert (await sys.service.step(aid)).lane=='own_novel'
    denied=await sys.service.step(aid)
    assert denied.reason=='secondary_images_not_ready'
    state=(await read(sys,aid)).scan_state_json
    assert state['lanes']['own_novel']['done'] and not state['lanes']['own_illust']['done']
    assert state['lanes']['own_illust']['cursor'] is None
    sys.service.disk=sys.policy
    assert (await sys.service.step(aid)).lane=='own_illust'
    assert (await read(sys,aid)).scan_state_json is None


async def test_pause_after_remote_page_and_account_mismatch(sys):
    aid=await author(sys,20,'direct_follow')
    await sys.control.set_paused(False)
    sys.client.account=11
    with pytest.raises(PixivAuthenticationError):
        await sys.service.step(aid)
    assert not sys.client.calls
    sys.client.account=10
    async def pause():
        await sys.control.set_paused(True)
    sys.client.pause_on=pause
    assert (await sys.service.step(aid)).outcome=='paused'
    assert (await read(sys,aid)).scan_state_json is None
    assert '30' not in await subscribe_ids(sys)
    sys.client.pause_on=None
    await sys.control.set_paused(False)
    assert (await sys.service.step(aid)).lane=='related_following'
    assert '30' in await subscribe_ids(sys)


async def test_queue_lease_fence(sys):
    await sys.control.set_paused(False)
    q=ArchiveDispatchQueue(sys.redis,lease_ms=100)
    assert await q.enqueue(account_id=10,work_type='manga',pixiv_id=42,author_id=1)=='queued'
    assert await q.enqueue(account_id=10,work_type='illust',pixiv_id=42,author_id=1)=='duplicate'
    first=await q.claim()
    assert first.kind=='illust'
    assert await q.renew(first)
    import asyncio
    await asyncio.sleep(0.12)
    second=await q.claim()
    assert first.key==second.key and first.token!=second.token
    assert not await q.finish(first)
    assert await q.finish(second)
    assert (await q.status())['running']==0


def test_cursor_scope_and_progress():
    nxt=SyncService._next_cursor
    assert nxt({'offset':'2'},None,uid=10,restrict='public',lane='following')=={'offset':2}
    assert nxt({'max_bookmark_id':'50'},None,uid=10,restrict='private',lane='bookmark_novel')=={'max_bookmark_id':50,'user_id':10,'restrict':'private'}
    with pytest.raises(ValueError):
        nxt({'offset':2},{'offset':2},uid=10,restrict='public',lane='following')
    with pytest.raises(ValueError):
        nxt({'user_id':11,'max_bookmark_id':50},None,uid=10,restrict='private',lane='bookmark_novel')
    with pytest.raises(ValueError):
        nxt({'max_bookmark_id':50,'restrict':'public'},None,uid=10,restrict='private',lane='bookmark_novel')
    with pytest.raises(ValueError):
        nxt({'offset':2,'req_auth':False},None,uid=10,restrict='public',lane='own_novel')


async def test_main_bookmark_series_expansion_and_scheduler_routing(sys):
    source=await sub(sys,'bookmarks')
    async with sys.sessions() as s:
        row=await s.get(SyncSubscription,source)
        row.expand_series=True
        await s.commit()
    novel=item(123,99)
    novel.series_id='456'
    novel.series_type='novel'
    sys.client.bookmarks=[novel]
    await sys.control.set_paused(False)
    assert (await sys.service.step(source)).lane=='bookmark_novel'
    async with sys.sessions() as s:
        r=(await s.scalars(select(SyncSubscription).where(SyncSubscription.type=='novel_series'))).one()
        sid=r.id
        assert r.target_id=='456' and r.frontier_json['v10_direct_series_account']=='10'
    assert sid in await sys.service.due()
    async def series_detail(pixiv_id):
        return dict(series_id=pixiv_id,series_type='novel',title='s',caption=None,
                    author_id='99',author_name='a',published_total=1,
                    works=[dict(id=123,kind='novel',order=1)])
    sys.client.discover_novel_series=series_detail
    assert (await sys.service.step(sid)).outcome=='discovered'
    result=await sys.service.step(sid)
    assert result.outcome=='complete' and result.lane=='series'
    # Same work from main bookmark and series: one active queue identity.
    assert (await sys.queue.status())['queued']==1


async def test_profile_lane_is_independent(sys):
    aid=await author(sys,20,'direct_bookmark')
    await sys.control.set_paused(False)
    from types import SimpleNamespace
    class Profiles:
        calls=[]
        async def refresh(self,id):
            self.calls.append(id)
            return SimpleNamespace(outcome='updated')
    profiles=Profiles()
    sys.service.profiles=profiles
    assert (await sys.service.step(aid)).lane=='profile'
    assert profiles.calls==[20]
    assert (await read(sys,aid)).scan_state_json['lanes']['profile']['done']
    assert not sys.client.calls


async def only_novels(sys, sid):
    async with sys.sessions() as s:
        r=await s.get(SyncSubscription,sid)
        r.include_illust=False
        await s.commit()


def install_bookmark_pages(sys, ids, *, page_size=20):
    """A bookmark cursor advances in bookmark order, never by Pixiv work ID."""
    async def fetch(uid, restrict, cursor):
        offset=0 if cursor is None else 10000-cursor['max_bookmark_id']
        sys.client.calls.append(('bookmark_novel',uid,restrict,cursor))
        nxt=offset+page_size
        return DiscoveryPage(items=[item(wid,99) for wid in ids[offset:nxt]],
                             next_params={'max_bookmark_id':10000-nxt} if nxt<len(ids) else None)
    sys.client.discover_bookmark_novels=fetch


async def finish_scan(sys,sid):
    results=[]
    for _ in range(50):
        results.append(await sys.service.step(sid))
        if (await read(sys,sid)).scan_state_json is None:
            return results
    raise AssertionError('Scan did not finish')


async def drain(sys):
    ids=[]
    while claim:=await sys.queue.claim():
        ids.append(claim.pixiv_id)
        assert await sys.queue.finish(claim)
    return ids


async def test_incremental_ordered_overlap_and_periodic_full(sys):
    from datetime import timedelta
    from app.repositories.v10_archive import now
    sid=await sub(sys,'bookmarks',restrict='private')
    await only_novels(sys,sid)
    await sys.control.set_paused(False)
    baseline=list(range(100,280))
    install_bookmark_pages(sys,baseline)
    assert len(await finish_scan(sys,sid))==9
    assert await drain(sys)==baseline
    base=(await read(sys,sid)).frontier_json['lanes']['bookmark_novel']
    assert base['head']==[str(x) for x in baseline[:60]]
    assert base['last_mode']=='full' and base['pages']==9
    # A NEW bookmark can be for a much older work ID. Match on ORDER, not ID.
    install_bookmark_pages(sys,[3,4]+baseline)
    sys.client.calls.clear()
    result=await finish_scan(sys,sid)
    assert len(result)==4 and result[-1].reason=='incremental_boundary'
    assert (await drain(sys))[:2]==[3,4]
    frontier=(await read(sys,sid)).frontier_json['lanes']['bookmark_novel']
    assert frontier['last_full_at']==base['last_full_at']
    assert frontier['head'][:2]==['3','4'] and frontier['last_mode']=='incremental'
    # Removing an anchor breaks the exact overlap. No early termination.
    changed=[3,4]+baseline[1:]
    install_bookmark_pages(sys,changed)
    result=await finish_scan(sys,sid)
    assert len(result)==10 and result[-1].reason is None
    assert set(await drain(sys))==set(changed)
    # Seven-day sweep reaches a late insertion that the overlap cannot see.
    async with sys.sessions() as s:
        row=await s.get(SyncSubscription,sid)
        value=dict(row.frontier_json)
        lane=dict(value['lanes']['bookmark_novel'])
        lane['last_full_at']=(now()-timedelta(days=8)).isoformat()
        value['lanes']={'bookmark_novel':lane};row.frontier_json=value
        await s.commit()
    changed.insert(150,5)
    install_bookmark_pages(sys,changed)
    assert len(await finish_scan(sys,sid))==10
    assert 5 in await drain(sys)
    assert (await read(sys,sid)).frontier_json['lanes']['bookmark_novel']['last_mode']=='full'


async def test_incremental_partial_page_never_advances_boundary(sys):
    sid=await sub(sys,'bookmarks')
    await only_novels(sys,sid)
    await sys.control.set_paused(False)
    baseline=list(range(100,200))
    install_bookmark_pages(sys,baseline)
    await finish_scan(sys,sid);await drain(sys)
    old=(await read(sys,sid)).frontier_json
    sys.queue.max_pending=1
    install_bookmark_pages(sys,[2]+baseline)
    result=await sys.service.step(sid)
    assert result.reason=='full'
    saved=await read(sys,sid)
    assert saved.frontier_json==old
    progress=saved.scan_state_json['lanes']['bookmark_novel']
    assert progress['plan']['pages']==0 and progress['plan']['head']==[]
    assert progress['accepted']==['novel:2']
    assert await drain(sys)==[2]
    # Change the content while the first page was waiting for admission.
    install_bookmark_pages(sys,[1,2]+baseline)
    assert (await sys.service.step(sid)).reason=='page_changed_restart'
    saved=await read(sys,sid)
    assert saved.frontier_json==old and saved.scan_state_json['lanes']['bookmark_novel']['plan']['mode']=='full'
    assert saved.scan_state_json['lanes']['bookmark_novel']['cursor'] is None
    sys.queue.max_pending=10000
    await finish_scan(sys,sid)
    assert (await drain(sys))[:2]==[1,2]


async def test_policy_change_restarts_and_invalid_page_keeps_frontier(sys):
    sid=await sub(sys,'bookmarks')
    await only_novels(sys,sid)
    await sys.control.set_paused(False)
    install_bookmark_pages(sys,list(range(100,220)))
    await finish_scan(sys,sid);await drain(sys)
    old=(await read(sys,sid)).frontier_json
    await sys.service.step(sid)
    # Continue from a nonzero cursor only with the original policy.
    assert (await read(sys,sid)).scan_state_json['lanes']['bookmark_novel']['cursor']
    async with sys.sessions() as s:
        row=await s.get(SyncSubscription,sid)
        row.expand_series=True
        await s.commit()
    sys.client.calls.clear()
    await sys.service.step(sid)
    assert sys.client.calls[0][-1] is None
    progress=(await read(sys,sid)).scan_state_json['lanes']['bookmark_novel']
    assert progress['plan']['mode']=='full' and progress['plan']['pages']==1
    async def broken(*args):
        return DiscoveryPage(items=[],valid_for_frontier=False)
    sys.client.discover_bookmark_novels=broken
    state=(await read(sys,sid)).scan_state_json
    with pytest.raises(ValueError,match='invalid Pixiv'):
        await sys.service.step(sid)
    row=await read(sys,sid)
    assert row.frontier_json==old and row.scan_state_json==state


async def test_gated_images_do_not_starve_later_novel_cycle(sys,monkeypatch):
    from datetime import timedelta
    from app.repositories.v10_archive import now
    import app.services.v10_sync as module
    aid=await author(sys,30,'related_follow')
    await sys.control.set_paused(False)
    sys.client.own=[item(200,30)]
    sys.service.disk=DiskAdmissionPolicy(secondary_image_min_free_bytes=3,all_image_min_free_bytes=2,all_archive_min_free_bytes=1)
    await sys.service.step(aid)
    assert (await sys.service.step(aid)).reason=='secondary_images_not_ready'
    await drain(sys)
    row=await read(sys,aid)
    assert row.frontier_json['lanes']['own_novel']['head']==['200']
    later=now()+timedelta(days=2)
    monkeypatch.setattr(module,'now',lambda:later)
    sys.client.own=[item(201,30),item(200,30)]
    # Image lane remains blocked; novels become due independently.
    for _ in range(3):
        if (await sys.service.step(aid)).lane=='own_novel':
            break
    else:pytest.fail('Novel lane starved')
    assert 201 in await drain(sys)
    row=await read(sys,aid)
    assert row.frontier_json['lanes']['own_novel']['head']==['201','200']
    assert row.scan_state_json is not None


async def test_incremental_skips_only_active_registered_anchor_jobs(sys):
    from app.models.v10 import Work
    from app.repositories.v10_archive import ArchiveRepository, RegisteredFile
    from app.schemas.pixiv import RemoteSnapshot
    sid=await sub(sys,'bookmarks')
    await only_novels(sys,sid)
    await sys.control.set_paused(False)
    baseline=list(range(100,200))
    install_bookmark_pages(sys,baseline)
    await finish_scan(sys,sid);await drain(sys)
    async with sys.sessions() as s:
        for wid in (100,101):
            folder=sys.service.archive_root/'novel'/str(wid)/'versions'/'1'
            snap=RemoteSnapshot(pixiv_id=wid,work_type=WorkType.NOVEL,
                                author_id=99,title='test',version_token='a'*64)
            work,_=await ArchiveRepository(s).register_version(snap,expected_version=None,
                storage_path=str(folder),files=[RegisteredFile(0,'novel_txt','novel.txt',1,'b'*64)])
            if wid==101:work.status='unavailable'
        # A DB identity alone does NOT qualify if the current version is missing.
        s.add(Work(work_kind='novel',type='novel',pixiv_id='102',author_id='99',
                   title='bad pointer',version_token='c'*64,current_version_no=1))
        await s.commit()
    install_bookmark_pages(sys,[1]+baseline)
    result=await finish_scan(sys,sid)
    assert result[-1].reason=='incremental_boundary'
    queued=await drain(sys)
    assert 100 not in queued and {1,101,102}.issubset(queued)
    # An expired full scan re-enqueues even the active known item for local
    # registered-file/compression verification.
    from datetime import timedelta
    from app.repositories.v10_archive import now
    async with sys.sessions() as s:
        r=await s.get(SyncSubscription,sid)
        from copy import deepcopy
        frontier=deepcopy(r.frontier_json)
        frontier['lanes']['bookmark_novel']['last_full_at']=(now()-timedelta(days=8)).isoformat()
        r.frontier_json=frontier
        await s.commit()
    await finish_scan(sys,sid)
    assert 100 in await drain(sys)

async def test_secondary_compression_gate_defers_only_image_lane(sys):
    from app.queues.compression import CompressionQueue
    from app.services.v10_download_admission import SecondaryImageGate
    cq=CompressionQueue(sys.redis,max_pending=1,default_paused=True)
    gate=SecondaryImageGate(cq,enabled=True)
    gate.mark_verified()
    sys.service.secondary_gate=gate
    aid=await author(sys,30,'related_follow')
    await sys.control.set_paused(False)
    sys.client.own=[item(200,30)]
    assert (await sys.service.step(aid)).lane=='own_novel'
    assert (await sys.service.step(aid)).reason=='secondary_compression_paused'
    await cq.pause(False)
    assert await cq.enqueue(1)=='queued'
    assert (await sys.service.step(aid)).reason=='secondary_compression_full'
    claim=await cq.claim()
    assert await cq.defer(claim,delay_ms=1,failure=True,hold_reason='test')
    assert (await sys.service.step(aid)).reason=='secondary_compression_failed'
    assert await cq.retry_failed(1)
    assert await cq.finish(await cq.claim())
    assert (await sys.service.step(aid)).lane=='own_illust'
    assert (await read(sys,aid)).scan_state_json is None


async def test_helper_incremental_author_cursor_and_authoritative_full_scan(sys):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.repositories.v10_archive import now
    from app.services.v10_auxiliary import AuxiliaryArchivePool
    from app.services.v10_sync_frontier import scope_for

    await sys.control.set_paused(False)
    sid=await author(sys,20,'related_follow')
    await only_novels(sys,sid)
    anchor=[str(i) for i in range(100,120)]
    async with sys.sessions() as s:
        row=await s.get(SyncSubscription,sid)
        row.frontier_json=dict(v10_work_frontier=1,scope=scope_for(row,'10','related_follow'),
            lanes={'own_novel':dict(head=anchor,last_full_at=now().isoformat())})
        await s.commit()
    original=(await read(sys,sid)).frontier_json
    helpers=[]
    for aid in (11,12):
        client=Client()
        client.account=aid
        client.public_only=True
        async def fetch(uid,cursor,client=client):
            client.calls.append((uid,cursor))
            ids=[999]+list(range(100,110)) if cursor is None else list(range(110,120))
            return DiscoveryPage(items=[item(i,uid).model_copy(update={'public_confirmed':True}) for i in ids],
                                 next_params={'offset':11} if cursor is None else None)
        client.discover_author_novels=fetch
        helpers.append((aid,SimpleNamespace(primary=False,client=client)))
    pool=AuxiliaryArchivePool(helpers)
    sys.service.auxiliary=pool
    assert await sys.service.classify(sid)=='public'
    assert (await sys.service.step(sid,role='primary')).outcome=='role_changed'
    assert (await sys.service.step(sid,role='public')).outcome=='page'
    state=(await read(sys,sid)).scan_state_json
    assert state['lanes']['own_novel']['plan']['reader_account']=='11'
    busy_slot=pool.acquire('11')
    try:
        assert (await sys.service.step(sid,role='public')).outcome=='busy'
        assert (await read(sys,sid)).scan_state_json==state
    finally:
        pool.release(busy_slot)
    assert (await sys.service.step(sid,role='public')).outcome=='page'
    assert (await read(sys,sid)).scan_state_json is None
    assert (await read(sys,sid)).frontier_json==original
    assert len(helpers[0][1].client.calls)==2 and not helpers[1][1].client.calls
    assert not sys.client.calls
    assert set(await drain(sys))=={999,*range(100,120)}
    # Subsequent paired pages cannot jump to a free helper when the pinned one is busy.
    assert (await sys.service.step(sid)).outcome=='page'
    pinned=(await read(sys,sid)).scan_state_json['lanes']['own_novel']['plan']['reader_account']
    busy=pool.acquire(pinned)
    try:
        result=await sys.service.step(sid)
        assert result.reason=='public_scan_primary_restart'
        state=(await read(sys,sid)).scan_state_json['lanes']['own_novel']
        assert state['cursor'] is None and state['plan']['reader_account']=='10'
    finally:
        pool.release(busy)
    assert (await sys.service.step(sid)).outcome=='page'
    assert sys.client.calls[-1]==('own_novel',20,None)
    # The new full scan is still performed by primary after seven days.
    async with sys.sessions() as s:
        row=await s.get(SyncSubscription,sid)
        row.frontier_json=dict(original,lanes={'own_novel':dict(head=anchor,last_full_at=(now()-timedelta(days=8)).isoformat())})
        await s.commit()
    assert (await sys.service.step(sid)).outcome=='page'
    assert sys.client.calls[-1]==('own_novel',20,None)
