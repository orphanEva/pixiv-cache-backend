import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v10_library import make_library_router
from app.api.v10_media import byte_range, media_response
from app.models.v10 import V10Base, Work
from app.models.work import WorkType
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile
from app.schemas.pixiv import RemoteSnapshot
from app.services.v10_library import LibraryService, DecodedCache, MediaDenied
from app.services.v10_media import MediaBusy, PreparedMedia
from app.storage.transparent_storage import TransparentStorage

KEY = {'X-API-Key': 'x'*32}


@pytest.mark.asyncio
async def test_registered_large_raw_ranges_and_pinned_inode(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(V10Base.metadata.create_all)
        folder = tmp_path/'ugoira/7/versions/1'
        folder.mkdir(parents=True)
        raw = folder/'animation.mp4'
        # Large enough to exceed the old 32 MiB response limit.
        data = b'0123456789abcdef' * (33*1024**2//16)
        raw.write_bytes(data)
        small = folder/'cover.jpg'
        small.write_bytes(b'hello')
        async with factory() as s:
            await ArchiveRepository(s).register_version(
                RemoteSnapshot(pixiv_id=7,work_type=WorkType.UGOIRA,author_id=55,
                               author_name='a',title='test',version_token='a'*64),
                expected_version=None,storage_path=str(folder),
                files=[RegisteredFile(0,'ugoira_mp4',raw.name,len(data),hashlib.sha256(data).hexdigest()),
                       RegisteredFile(0,'image',small.name,5,hashlib.sha256(b'hello').hexdigest())])
            await s.commit()
        svc = LibraryService(factory,TransparentStorage(tmp_path),DecodedCache())
        files = {f['filename']:f for f in (await svc.detail('illust',7))['files']}
        fid = files[raw.name]['id']
        url = files[raw.name]['download_url']
        app = FastAPI()
        app.include_router(make_library_router(svc,'x'*32))
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            assert (await client.get(url,headers={'Range':'bytes=0-3'})).status_code == 401
            r = await client.get(url,headers={**KEY,'Range':'bytes=1-5'})
            assert (r.status_code,r.content,r.headers['content-range']) == (206,b'12345',f'bytes 1-5/{len(data)}')
            assert r.headers['content-type'] == 'video/mp4'
            assert r.headers['content-length'] == '5'
            head = await client.head(url,headers={**KEY,'Range':'bytes=0-1'})
            assert head.status_code == 200 and head.content == b'' and int(head.headers['content-length']) == len(data)
            r = await client.get(url,headers={**KEY,'Range':'bytes=-4'})
            assert r.content == b'cdef'
            r = await client.get(url,headers={**KEY,'Range':f'bytes={len(data)-3}-'})
            assert r.content == b'def'
            r = await client.get(url,headers={**KEY,'Range':f'bytes={len(data)}-'})
            assert r.status_code == 416 and r.headers['content-range']==f'bytes */{len(data)}'
            assert (await client.get(url,headers={**KEY,'Range':'bytes=0-1,4-5'})).status_code == 416
            cover = files[small.name]['download_url']
            r = await client.get(cover,headers={**KEY,'Range':'bytes=0-1','If-Range':'"old"'})
            assert (r.status_code,r.content)==(200,b'hello')
            assert not svc.cache.entries
            assert len(svc.raw_reader.verified) == 2
            # Same-size corruption invalidates the cached hash fingerprint.
            small.write_bytes(b'HELLO')
            assert (await client.get(cover,headers=KEY)).status_code == 503
            with pytest.raises(ValueError):
                await svc.media('illust',7,1,fid)
            handle = await svc.open_media('illust',7,1,fid)
            raw.unlink()
            assert b''.join([b async for b in handle.chunks(2,7)])==b'23456'
            assert handle.closed and handle.raw.fd is None
            # All slots returned, including failed HTTP requests.
            assert svc.media_slots._value == 8
            async with factory() as s:
                await s.execute(update(Work).values(status='private'))
                await s.commit()
            assert (await client.get(url,headers=KEY)).status_code == 403
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_decoded_size_and_midstream_revocation():
    checks = []
    async def guard():
        checks.append(1)
        if len(checks)>1:
            raise MediaDenied('revoked')
    released = []
    p = PreparedMedia(None,b'x'*(5*1024**2),'image/png',guard,lambda:None,lambda:released.append(1))
    chunks = p.chunks(0,p.size)
    with pytest.raises(MediaDenied):
        async for _ in chunks:
            pass
    assert p.closed and released == [1]
    p = PreparedMedia(None,b'converted','image/png',guard,lambda:None,lambda:released.append(2))
    response = media_response(p,SimpleNamespace(method='GET',headers={'range':'bytes=-3'}))
    assert response.status_code == 206 and response.headers['content-range']=='bytes 6-8/9'
    p.close()


@pytest.mark.parametrize('value,size,expected',[
    ('bytes=0-999',10,(0,10)),('bytes=-999',10,(0,10)),('bytes=2-',10,(2,10)),
])
def test_range_clamping(value,size,expected):
    assert byte_range(value,size)==expected


@pytest.mark.parametrize('value,size',[
    ('bytes=-0',10),('bytes=5-3',10),('bytes=0-0',0),('bytes=-',10),
    ('bytes=1-2,4-5',10),('bytes=999999999999999999999-',10),('items=0-1',10),
])
def test_invalid_ranges(value,size):
    with pytest.raises(ValueError):
        byte_range(value,size)


@pytest.mark.asyncio
async def test_decode_queue_distinct_keys_bounded():
    from threading import Event
    cache = DecodedCache(concurrency=1,max_pending=1)
    wait = Event()
    task = asyncio.create_task(cache.read('a',lambda:(wait.wait(3),b'a')[1]))
    try:
        await asyncio.sleep(.02)
        with pytest.raises(MediaBusy):
            await cache.read('b',lambda:b'b')
    finally:
        wait.set()
        assert await task==b'a'


@pytest.mark.asyncio
async def test_compressed_png_range_actual_representation(tmp_path):
    from app.storage.transparent_storage import Asset
    from test_v10_foundation import TestCodec, make_png

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(V10Base.metadata.create_all)
        folder = tmp_path/'illust/8/versions/1'
        folder.mkdir(parents=True)
        registered = []
        for i in range(3):
            path = folder/f'{i}.png'
            make_png(path)
            data = path.read_bytes()
            registered.append(RegisteredFile(i,'image',path.name,len(data),hashlib.sha256(data).hexdigest()))
        async with factory() as s:
            await ArchiveRepository(s).register_version(
                RemoteSnapshot(pixiv_id=8,work_type=WorkType.ILLUST,author_id=55,
                               author_name='a',title='test',version_token='a'*64,page_count=3),
                expected_version=None,storage_path=str(folder),files=registered)
            await s.commit()
        storage = TransparentStorage(tmp_path,TestCodec())
        original = (folder/'1.png').read_bytes()
        asset = Asset(folder,'1.png',hashlib.sha256(original).hexdigest(),len(original),'illust','image',1,3)
        assert storage.compress(asset,remove_original=True)=='compressed'
        assert not (folder/'1.png').exists()
        decoded = storage.read(asset)
        assert len(decoded)!=len(original)
        svc = LibraryService(factory,storage,DecodedCache())
        file = next(f for f in (await svc.detail('illust',8))['files'] if f['page_index']==1)
        app = FastAPI()
        app.include_router(make_library_router(svc,'x'*32))
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            url = file['download_url']
            r = await client.get(url,headers={**KEY,'Range':'bytes=-12'})
            assert r.status_code==206 and r.content==decoded[-12:]
            assert r.headers['content-range']==f'bytes {len(decoded)-12}-{len(decoded)-1}/{len(decoded)}'
            assert svc.cache.bytes==len(decoded)
            assert int((await client.head(url,headers=KEY)).headers['content-length'])==len(decoded)
            async with factory() as s:
                await s.execute(update(Work).values(status='private'))
                await s.commit()
            assert (await client.get(url,headers=KEY)).status_code==403
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_response_releases_on_send_failure():
    async def guard():
        pass
    released = []
    p = PreparedMedia(None,b'data','image/png',guard,lambda:None,lambda:released.append(1))
    response = media_response(p,SimpleNamespace(method='GET',headers={}))
    async def send(message):
        raise OSError('disconnected')
    async def receive():
        await asyncio.sleep(1)
        return {'type':'http.disconnect'}
    with pytest.raises(Exception):
        await response({'type':'http','asgi':{'spec_version':'2.4'}},receive,send)
    assert p.closed and released==[1]
