import hashlib
import asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
import pytest
from app.models.v10 import V10Base, Work
from app.models.work import WorkType
from app.schemas.pixiv import RemoteSnapshot
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile
from app.repositories.v10_library import LibraryRepository
from app.services.v10_library import LibraryService, DecodedCache, MediaDenied
from app.storage.transparent_storage import TransparentStorage

@pytest.mark.asyncio
async def test_local_library_namespace_standalone_and_revocation(tmp_path):
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    factory=async_sessionmaker(engine,expire_on_commit=False)
    try:
        async with engine.begin() as conn:await conn.run_sync(V10Base.metadata.create_all)
        async with factory() as session:
            r=ArchiveRepository(session)
            for kind,number,series,body in [(WorkType.NOVEL,7,None,b'body'),(WorkType.ILLUST,7,'77',b'picture'),(WorkType.NOVEL,8,'77',b'chapter')]:
                folder=tmp_path/kind.value/str(number)/'versions'/'1';folder.mkdir(parents=True)
                ft='novel_txt' if kind==WorkType.NOVEL else 'image'
                filename='novel.txt' if ft=='novel_txt' else '0.jpg'
                (folder/filename).write_bytes(body)
                snap=RemoteSnapshot(pixiv_id=number,work_type=kind,author_id=55,author_name='a',title='test',version_token='a'*64,series_id=series)
                await r.register_version(snap,expected_version=None,storage_path=str(folder),files=[RegisteredFile(0,ft,filename,len(body),hashlib.sha256(body).hexdigest())])
            await session.commit()
        svc=LibraryService(factory,TransparentStorage(tmp_path),DecodedCache(max_bytes=100))
        assert [x['pixiv_id'] for x in await svc.works(kind='novel')]==['7']
        assert await svc.works(kind='illust')==[]
        v=await svc.detail('novel',7);i=await svc.detail('illust',7)
        assert v['id']!=i['id'] and 'novel_content' not in v
        assert await svc.novel_body(7)=='body'
        assert await svc.media('illust',7,1,i['files'][0]['id'])==(b'picture','image/jpeg')
        with pytest.raises(FileNotFoundError):await svc.media('novel',7,1,i['files'][0]['id'])
        async with factory() as s:
            await s.execute(update(Work).where(Work.work_kind=='novel',Work.pixiv_id=='7').values(status='private'));await s.commit()
        assert not (await svc.detail('novel',7))['files']
        with pytest.raises(MediaDenied):await svc.novel_body(7)
        with pytest.raises(MediaDenied):await svc.media('novel',7,1,v['files'][0]['id'])
        async with factory() as s:
            r=LibraryRepository(s);assert len((await r.series_detail('novel',77))[1])==1
    finally:await engine.dispose()

@pytest.mark.asyncio
async def test_cache_dedup_and_byte_limit():
    cache=DecodedCache(max_bytes=4,ttl=.01,concurrency=1)
    calls=[]
    def loader():calls.append(1);return b'abcd'
    assert await asyncio.gather(cache.read('a',loader),cache.read('a',loader))==[b'abcd',b'abcd']
    assert len(calls)==1 and cache.bytes==4
    await cache.read('b',lambda:b'xy')
    assert cache.bytes==2 and 'a' not in cache.entries
    await asyncio.sleep(.02)
    await cache.read('c',lambda:b'12345')
    assert cache.bytes==0

@pytest.mark.asyncio
async def test_router_factory_auth_and_local_only():
    from fastapi import FastAPI
    from httpx import AsyncClient,ASGITransport
    from app.api.v10_library import make_library_router
    class Service:
        async def works(self,**kwargs): return [{'id':1}]
    app=FastAPI();app.include_router(make_library_router(Service(),'x'*32))
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.get('/api/library/works?kind=novel')).status_code==401
        response=await client.get('/api/library/works?kind=novel',headers={'X-API-Key':'x'*32})
        assert response.status_code==200 and response.json()['items']==[{'id':1}]
        assert (await client.post('/api/library/works?kind=novel',headers={'X-API-Key':'x'*32})).status_code==405
