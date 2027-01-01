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
