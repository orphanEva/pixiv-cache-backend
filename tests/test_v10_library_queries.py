import asyncio
import hashlib

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.api.v10_library import make_library_router
from app.models.v10 import V10Base, Work, Series, SeriesMember
from app.models.work import WorkType
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile
from app.repositories.v10_library_stats import LibraryStatsRepository
from app.schemas.pixiv import RemoteSnapshot
from app.services.v10_library import LibraryService, DecodedCache
from app.services.v10_library_stats import LibraryStatsService
from app.storage.transparent_storage import TransparentStorage


@pytest.fixture
async def library(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    statements = []
    event.listen(engine.sync_engine, 'before_cursor_execute', lambda *args: statements.append(args[2]))
    try:
        async with engine.begin() as conn:
            await conn.run_sync(V10Base.metadata.create_all)

        async def register(session, ident, kind, *, series=None, order=None, version=None, tags=None):
            folder = tmp_path / kind.value / str(ident) / 'versions' / str((version or 0)+1)
            folder.mkdir(parents=True)
            data = b'new version' if version else b'original'
            file_type, filename = ('novel_txt', 'novel.txt') if kind == WorkType.NOVEL else ('image','0.jpg')
            (folder / filename).write_bytes(data)
            snap = RemoteSnapshot(pixiv_id=ident, work_type=kind, author_id=99, author_name='author',
                  title=f'work {ident}', version_token=('b' if version else 'a')*64,
                  series_id=series, series_order=order, tags=tags or [])
            return await ArchiveRepository(session).register_version(snap, expected_version=version,
                storage_path=str(folder), files=[RegisteredFile(0,file_type,filename,len(data),hashlib.sha256(data).hexdigest())])
        tag = [{'name':'猫%','translated_name':'cat'}]
        async with sessions() as s:
            await register(s, 7, WorkType.ILLUST, tags=tag)
            await register(s, 7, WorkType.NOVEL)
            await register(s, 70, WorkType.ILLUST, tags=tag)
            await register(s, 71, WorkType.MANGA)
            await register(s, 72, WorkType.UGOIRA)
            await register(s, 81, WorkType.MANGA, series='101', order=2, tags=tag)
            await register(s, 82, WorkType.ILLUST, series='101', order=1, tags=tag)
            await register(s, 83, WorkType.MANGA, series='101', order=None)
            await register(s, 7, WorkType.ILLUST, version=1, tags=tag)
            series_id = await s.scalar(select(Series.id).where(Series.pixiv_id=='101'))
            s.add(SeriesMember(series_id=series_id,pixiv_work_id='84',series_order=2,status='discovered'))
            await s.commit()
        service = LibraryService(sessions, TransparentStorage(tmp_path), DecodedCache())
        yield service, sessions, statements
    finally:
        if 'service' in locals():
            await service.statistics.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_categories_exact_id_translated_tag_and_first_page(library):
    svc, _, statements = library
    statements.clear()
    rows = await svc.works(kind='illust')
    assert {x['pixiv_id'] for x in rows} == {'7','70'}
    assert len(statements) == 2
    assert next(x for x in rows if x['pixiv_id']=='7')['cover_url'].startswith('/media/illust/7/versions/2/')
    assert [x['pixiv_id'] for x in await svc.works(kind='illust',search='7')] == ['7']
    assert [x['pixiv_id'] for x in await svc.works(kind='manga')] == ['71']
    assert [x['pixiv_id'] for x in await svc.works(kind='ugoira')] == ['72']
    assert (await svc.works(kind='novel'))[0]['cover_url'] is None
    assert len(await svc.works(kind='illust',search='cat')) == 2
    assert len(await svc.works(kind='illust',search='%')) == 2
    assert await svc.works(kind='manga',search='%') == []
    tag = (await svc.tags(search='cat'))[0]
    assert tag['name']=='猫%' and tag['works']==4
    assert len(await svc.works(kind='illust',tag_id=tag['id']))==2
    assert (await svc.author('99'))['counts']['illust']==3


@pytest.mark.asyncio
async def test_series_cover_and_cursor_including_missing_and_unknown_order(library):
    svc, sessions, _ = library
    assert (await svc.series(kind='manga'))[0]['cover_url'].startswith('/media/illust/82/versions/1/')
    async with sessions() as s:
        await s.execute(update(Work).where(Work.pixiv_id=='82').values(status='private'))
        await s.commit()
    assert (await svc.series(kind='manga'))[0]['cover_url'].startswith('/media/illust/81/versions/1/')
    ids=[]
    cursor={}
    while True:
        detail=await svc.series_detail('manga','101',limit=1,**cursor)
        ids.extend(c['pixiv_id'] for c in detail['chapters'])
        cursor=detail['next_cursor']
        if not cursor:break
        assert len(ids)<5
    assert ids==['82','81','84','83']
    async with sessions() as s:
        await s.execute(update(Work).where(Work.pixiv_id=='7',Work.work_kind=='illust').values(status='deleted'))
        await s.commit()
    assert (await svc.works(kind='illust',search='7'))[0]['cover_url'] is None
    assert len(await svc.works(kind='illust',status='deleted'))==1


@pytest.mark.asyncio
async def test_stats_and_http_exact_pagination(library):
    svc, sessions, _ = library
    async with sessions() as s:
        repo=LibraryStatsRepository(s)
        a=await repo.overview()
        b=await repo.storage()
    assert a['works_total']==8 and a['versions']==9 and a['authors']==1
    assert a['standalone_by_type']==dict(novel=1,illust=2,manga=1,ugoira=1)
    assert a['chapters_by_type']==dict(novel=0,illust=1,manga=2,ugoira=0)
    assert b['registered_files']==9 and b['current_files']==8 and b['historical_files']==1
    assert b['historical_original_bytes']==8 and b['registered_original_bytes']==75
    app=FastAPI(); app.include_router(make_library_router(svc,'x'*32))
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test', headers={'X-API-Key':'x'*32}) as client:
        uns=await client.get('/api/library/tags',headers={'X-API-Key':'wrong'})
        assert uns.status_code==401
        first=(await client.get('/api/library/works?kind=illust&limit=1')).json()
        second=(await client.get(f"/api/library/works?kind=illust&limit=1&before_id={first['next_cursor']}")).json()
        assert second['next_cursor'] is None and first['items'][0]['id']!=second['items'][0]['id']
        assert (await client.get('/api/library/tags?limit=1')).json()['next_cursor'] is None
        assert (await client.get('/api/library/authors/99')).status_code==200
        assert (await client.get('/api/library/authors/123')).status_code==404
        cold=await client.get('/api/library/stats')
        assert cold.status_code==503
        await asyncio.gather(*svc.statistics.tasks.values())
        assert (await client.get('/api/library/stats')).json()['works_total']==8
        assert (await client.get('/api/library/stats/storage')).status_code==503
        await asyncio.gather(*svc.statistics.tasks.values())
        assert (await client.get('/api/library/stats/storage')).json()['registered_files']==9
        assert (await client.get('/api/library/series/manga/101?after_order=1')).status_code==422


@pytest.mark.asyncio
async def test_stats_single_flight_stale_and_failure_backoff(library, monkeypatch):
    _,sessions,_=library
    stats=LibraryStatsService(sessions, ttl=0, retry_delay=60)
    calls=[]
    async def fake(self):
        calls.append(1)
        if len(calls)>1:
            raise RuntimeError('simulated unavailable database')
        return {'works_total':8}
    monkeypatch.setattr(LibraryStatsRepository,'overview',fake)
    try:
        assert all(stats.read('overview') is None for _ in range(20))
        await asyncio.gather(*stats.tasks.values())
        assert len(calls)==1
        assert all(stats.read('overview')['stale'] for _ in range(20))
        await asyncio.gather(*stats.tasks.values())
        assert stats.read('overview')['works_total']==8
        assert not stats.tasks and len(calls)==2
    finally:await stats.close()
