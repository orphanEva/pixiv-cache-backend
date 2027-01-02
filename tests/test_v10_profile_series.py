from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import hashlib

import fakeredis.aioredis
import httpx
from PIL import Image
import pytest
from sqlalchemy import select,text
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker

from app.core.errors import PixivAuthenticationError
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.models.v10 import V10Base,Author,Series,SeriesMember,SyncSubscription
from app.models.work import WorkType
from app.queues.v10_archive_dispatch import ArchiveDispatchQueue,SyncControl
from app.repositories.v10_archive import ArchiveRepository,RegisteredFile
from app.repositories.v10_series import SeriesRepository
from app.schemas.pixiv import AuthorProfile,RemoteSnapshot
from app.services.v10_author_profile import AuthorProfileService
from app.services.v10_library import LibraryService,DecodedCache
from app.services.v10_series_sync import SeriesSyncService
from app.storage.transparent_storage import TransparentStorage
from app.storage.v10_avatar import AvatarStorage,safe_avatar_url


def png(color='red'):
    b=BytesIO()
    Image.new('RGB',(10,10),color).save(b,format='PNG')
    return b.getvalue()


def payload(kind='manga',sid=42,ids=(7,8)):
    return dict(series_id=sid,series_type=kind,title='collection',caption='desc',author_id='11',
                author_name='creator',published_total=len(ids),is_completed=False,
                works=[dict(id=i,kind=kind,order=n) for n,i in enumerate(ids,1)])


class Client:
    public_only=False
    account=10
    web_account=10
    def __init__(self):
        self.profile=AuthorProfile(pixiv_id=11,name='new',account='handle',description='bio',
                                   avatar_url='https://i.pximg.net/avatar.png')
        self.payload=payload()
        self.watched=[dict(series_id=42,series_type='manga')]
        self.calls=[]
    async def get_authenticated_user_id(self):return self.account
    async def get_authenticated_web_user_id(self,force=True):return self.web_account
    async def get_author_profile(self,uid):return self.profile
    async def discover_manga_series(self,sid):
        self.calls.append(sid)
        return self.payload
    discover_novel_series=discover_manga_series
    async def discover_followed_series(self,kind):
        return self.watched if kind=='manga' else []


@pytest.fixture
async def sys(tmp_path):
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as con:
        await con.run_sync(V10Base.metadata.create_all)
        await con.execute(text('insert into schema_version(id,version) values (1,10)'))
    sessions=async_sessionmaker(engine)
    redis=fakeredis.aioredis.FakeRedis()
    control=SyncControl(redis)
    await control.set_paused(False)
    q=ArchiveDispatchQueue(redis,max_pending=1)
    policy=DiskAdmissionPolicy(secondary_image_min_free_bytes=3,all_image_min_free_bytes=2,
                               all_archive_min_free_bytes=1,secondary_images_ready=True)
    c=Client()
    service=SeriesSyncService(sessions,redis,c,q,main_account_id=10,archive_root=tmp_path,disk_policy=policy)
    yield SimpleNamespace(sessions=sessions,redis=redis,control=control,q=q,policy=policy,client=c,service=service,root=tmp_path)
    await redis.aclose()
    await engine.dispose()


async def test_profile_fetch_and_preserve_avatar_on_failure(sys):
    async with sys.sessions() as s:
        await ArchiveRepository(s).author(11,name='old',discovery_type='direct_follow')
        await s.commit()
    requests=[]
    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(200,content=png(),headers={'content-type':'image/png'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        avatars=AvatarStorage(sys.root,http)
        service=AuthorProfileService(sys.sessions,sys.redis,sys.client,avatars,main_account_id=10,disk_policy=sys.policy)
        assert (await service.refresh(11)).avatar_updated
        async with sys.sessions() as s:
            a=await s.get(Author,'11')
            old=a.avatar_path
            assert (a.name,a.description,a.account,a.discovery_type)==('new','bio','handle','direct_follow')
            assert old.startswith('authors/11/') and 'https:' not in old
        assert avatars.read(11,old)==(png(),'image/png')
        assert not (await service.refresh(11)).avatar_updated
        assert len(list((sys.root/'authors'/'11').glob('*.png')))==1
        sys.client.profile.avatar_url='http://localhost:8080/avatar.png'
        sys.client.profile.description='updated'
        from unittest.mock import patch
        with patch('app.services.v10_author_profile.logger.warning') as warning:
            assert not (await service.refresh(11)).avatar_updated
        warning.assert_called_once()
        logged=warning.call_args.args[0] % warning.call_args.args[1:]
        assert 'author=11' in logged and 'type=ValueError' in logged
        assert 'localhost' not in logged and 'http://' not in logged
        assert len(requests)==2
        async with sys.sessions() as s:
            a=await s.get(Author,'11')
            assert (a.avatar_path,a.description)==(old,'updated')
        lib=LibraryService(sys.sessions,TransparentStorage(sys.root),DecodedCache())
        assert (await lib.authors())[0]['avatar_url']=='/api/library/authors/11/avatar'
        assert await lib.author_avatar('11')==(png(),'image/png')
        with pytest.raises(FileNotFoundError):await lib.author_avatar('12')
        sys.client.account=999
        with pytest.raises(PixivAuthenticationError):await service.refresh(11)


async def test_avatar_reject_malicious_redirect_and_invalid_image(tmp_path):
    requests=[]
    def handler(request):
        requests.append(str(request.url))
        return httpx.Response(302,headers={'location':'http://localhost:8080/'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=True) as http:
        avatars=AvatarStorage(tmp_path,http)
        with pytest.raises(httpx.HTTPStatusError):
            await avatars.fetch(11,'https://i.pximg.net/avatar.png')
        assert len(requests)==1
    for url in ('https://i.pximg.net.evil.com/a','https://user@i.pximg.net/a',
                'https://i.pximg.net:80/a','http://i.pximg.net/a'):
        assert not safe_avatar_url(url)
    avatars=AvatarStorage(tmp_path)
    with pytest.raises(ValueError):avatars.publish(11,b'not an image')
    path=avatars.publish(11,png())
    with pytest.raises(FileNotFoundError):avatars.read(12,path)
    (tmp_path/path).write_bytes(b'corrupt')
    with pytest.raises(FileNotFoundError):avatars.read(11,path)


async def test_series_resume_capacity_and_keep_history(sys):
    async with sys.sessions() as s:
        row=await SeriesRepository(s).subscribe('manga',42,account_id=10,direct_evidence=True)
        sid=row.id
        await s.commit()
    assert (await sys.service.step(sid)).outcome=='discovered'
    first=await sys.service.step(sid)
    assert (first.outcome,first.count,first.reason)==('deferred',1,'full')
    c=await sys.q.claim()
    assert c.pixiv_id==7
    assert await sys.q.finish(c)
    await sys.control.set_paused(True)
    assert (await sys.service.step(sid)).outcome=='paused'
    assert await sys.q.claim() is None
    await sys.control.set_paused(False)
    assert (await sys.service.step(sid)).outcome=='complete'
    c=await sys.q.claim()
    assert c.pixiv_id==8
    assert await sys.q.finish(c)
    assert sys.client.calls==[42] # resume uses SQL state, no repeated series fetch
    async with sys.sessions() as s:
        series=(await s.scalars(select(Series))).one()
        author=await s.get(Author,'11')
        assert author.local_manga_series_count==1 and author.discovery_type=='direct_bookmark'
        assert (await s.get(SyncSubscription,sid)).scan_state_json is None
        assert len((await s.scalars(select(SeriesMember))).all())==2
        # Later remote list omits a chapter, but immutable local membership stays.
        await SeriesRepository(s).reconcile('manga',42,payload(ids=(8,)),direct_evidence=True)
        await s.commit()
    async with sys.sessions() as s:
        assert len((await s.scalars(select(SeriesMember))).all())==2
        assert (await s.get(Author,'11')).local_manga_series_count==1


async def test_manga_illust_link_without_detail_series_and_namespace(sys):
    async with sys.sessions() as s:
        catalog=await SeriesRepository(s).reconcile('manga',42,payload(ids=(7,)))
        n=await SeriesRepository(s).reconcile('novel',42,payload('novel',42,(7,)))
        assert catalog.id!=n.id
        repo=ArchiveRepository(s)
        snap=RemoteSnapshot(pixiv_id=7,work_type=WorkType.ILLUST,author_id=11,title='chapter',
                            version_token='b'*64)
        file=RegisteredFile(0,'image','0.jpg',1,hashlib.sha256(b'x').hexdigest())
        w,_=await repo.register_version(snap,expected_version=None,storage_path=str(sys.root/'image'),files=[file])
        mid=w.id
        await s.commit()
    async with sys.sessions() as s:
        m=await s.get(SeriesMember,(catalog.id,'7'))
        n_member=await s.get(SeriesMember,(n.id,'7'))
        assert (m.work_id,m.status,m.series_order)==(mid,'archived',1)
        assert n_member.work_id is None and n_member.status=='discovered'
        # Detail response disagrees with authoritative series listing order.
        snap.series_id='42';snap.series_order=99
        await ArchiveRepository(s).mark_validated(snap,expected_version=1)
        await s.commit()
    async with sys.sessions() as s:
        assert (await s.get(SeriesMember,(catalog.id,'7'))).series_order==1


async def test_followed_series_only_verified_account_and_preserves_settings(sys):
    async with sys.sessions() as s:
        root=SyncSubscription(type='followed_series',target_id='self',include_novel=False,include_illust=True)
        s.add(root);await s.flush();sid=root.id
        existing=await SeriesRepository(s).subscribe('manga',42,account_id=10)
        existing.enabled=False
        child_id=existing.id
        await s.commit()
    sys.client.web_account=99
    with pytest.raises(PixivAuthenticationError):await sys.service.step(sid)
    sys.client.web_account=10
    assert (await sys.service.step(sid)).outcome=='complete'
    async with sys.sessions() as s:
        child=await s.get(SyncSubscription,child_id)
        assert not child.enabled and child.frontier_json['v10_direct_series_account']=='10'
    # Removed watchlist entries never remove child subscriptions.
    sys.client.watched=[]
    assert (await sys.service.step(sid)).outcome=='complete'
    async with sys.sessions() as s:
        assert await s.get(SyncSubscription,child_id) is not None


async def test_profile_backfill_includes_disabled_author(sys):
    from app.repositories.v10_subscriptions import SubscriptionRepository
    async with sys.sessions() as s:
        await SubscriptionRepository(s).observe_author(11,reason='related_bookmark')
        await ArchiveRepository(s).author(12)
        await s.commit()
    profiles=AuthorProfileService(sys.sessions,sys.redis,sys.client,AvatarStorage(sys.root),
                                  main_account_id=10,disk_policy=sys.policy)
    assert await profiles.missing_batch(limit=1)==['11']
    assert await profiles.missing_batch(after_id='11')==['12']
    await sys.control.set_paused(True)
    assert await profiles.missing_batch()==[]


async def test_secondary_series_waits_for_compression_without_skipping_members(sys):
    from app.queues.compression import CompressionQueue
    from app.services.v10_download_admission import SecondaryImageGate
    cq=CompressionQueue(sys.redis,default_paused=True)
    gate=SecondaryImageGate(cq,enabled=True)
    gate.mark_verified()
    sys.service.secondary_gate=gate
    async with sys.sessions() as s:
        await ArchiveRepository(s).author(11,discovery_type='related_follow')
        sid=(await SeriesRepository(s).subscribe('manga',42,account_id=10)).id
        await s.commit()
    assert (await sys.service.step(sid)).outcome=='discovered'
    assert (await sys.service.step(sid)).reason=='secondary_compression_paused'
    assert (await sys.q.status())['queued']==0
    await cq.pause(False)
    assert (await sys.service.step(sid)).reason=='full'
    assert (c:=await sys.q.claim()).pixiv_id==7
    assert await sys.q.finish(c)
    assert (await sys.service.step(sid)).outcome=='complete'
    assert (await sys.q.claim()).pixiv_id==8
    assert sys.client.calls==[42]


async def test_profile_backfill_preserves_exact_legacy_keys(sys):
    async with sys.sessions() as s:
        for aid in ('0','0002','11','12'):
            await ArchiveRepository(s).author(aid)
        await s.commit()
    profiles=AuthorProfileService(sys.sessions,sys.redis,sys.client,AvatarStorage(sys.root),
                                  main_account_id=10,disk_policy=sys.policy)
    assert await profiles.missing_batch(limit=1)==['0']
    assert await profiles.missing_batch(after_id='0',limit=1)==['0002']
    assert await profiles.missing_batch(after_id='0002',limit=1)==['11']
    for aid in ('0','0002'):
        assert (await profiles.refresh(aid)).outcome=='skipped_invalid_author_id'
    async with sys.sessions() as s:
        assert await s.get(Author,'0') is not None
        assert await s.get(Author,'0002') is not None


async def test_profile_public_reader_shared_pool_and_auth_failure(sys):
    from unittest.mock import AsyncMock
    from app.services.v10_auxiliary import AuxiliaryArchivePool,AuxiliaryReadDeferred
    from app.services.v10_monitor import RuntimeMonitor
    async with sys.sessions() as s:
        await ArchiveRepository(s).author(11)
        await s.commit()
    helper=Client()
    helper.account=99
    helper.public_only=True
    helper.profile.avatar_url=None
    helper.get_author_profile=AsyncMock(return_value=helper.profile)
    sys.client.get_author_profile=AsyncMock(side_effect=AssertionError('primary used'))
    pool=AuxiliaryArchivePool([(99,SimpleNamespace(primary=False,client=helper))])
    service=AuthorProfileService(sys.sessions,sys.redis,sys.client,AvatarStorage(sys.root),
                                 main_account_id=10,disk_policy=sys.policy,auxiliary=pool)
    monitor=RuntimeMonitor()
    with monitor.scope('profile'):
        assert (await service.refresh(11)).outcome=='updated'
        assert monitor.active['profile']['account_id']=='99'
    helper.get_author_profile.assert_awaited_once_with(11)
    assert pool.status()['busy']==0
    helper.account=98
    with pytest.raises(AuxiliaryReadDeferred):
        await service.refresh(11)
    assert pool.status()['auth_cooldown']==1
    assert not await sys.control.paused()
    sys.client.get_author_profile.assert_not_awaited()
