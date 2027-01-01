import hashlib
from pathlib import Path
from types import SimpleNamespace

import fakeredis.aioredis
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.core.errors import PixivNotFoundError, PixivRestrictedError, PrimaryArchiveRequired, ArchiveStorageError
from app.models.v10 import V10Base, Work, WorkVersion, WorkVersionFile
from app.models.work import WorkType
from app.schemas.pixiv import RemoteAsset, RemoteSnapshot
from app.services.v10_archive import ArchiveService
from app.storage.transparent_storage import TransparentStorage
from app.queues.compression import CompressionQueue
from app.services.v10_compression import CompressionService


class Client:
    public_only = False
    calls = 0
    error = None
    async def get_illust_snapshot(self, pixiv_id):
        self.calls += 1
        if self.error:
            raise self.error
        return self.snapshot.model_copy(deep=True)
    get_novel_snapshot = get_illust_snapshot


class Materializer:
    def __init__(self, root):
        self.root = root
        self.calls = 0
        self.fail = False
        self.partial = False
        self.deep_match = True
    def version_dir(self, kind, pixiv_id, number):
        return self.root / kind.value / str(pixiv_id) / 'versions' / str(number)
    def quarantine_uncommitted_version(self, kind, pixiv_id, number):
        path = self.version_dir(kind, pixiv_id, number)
        destination = path.with_name(f'quarantine-{number}')
        path.rename(destination)
        return destination
    async def materialize(self, snapshot, number):
        self.calls += 1
        if self.fail:
            raise OSError('simulated download failure')
        path = self.version_dir(snapshot.work_type, snapshot.pixiv_id, number)
        path.mkdir(parents=True)
        files = []
        def write(index, kind, filename, data):
            p = path / filename
            p.write_bytes(data)
            files.append(dict(page_index=index, file_type=kind, local_path=str(p),
                              size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))
        if snapshot.work_type == WorkType.NOVEL:
            write(0, 'novel_txt', 'novel.txt', snapshot.text_content.encode())
        for a in snapshot.assets[:1] if self.partial else snapshot.assets:
            write(a.page_index, 'image', a.filename, f'{snapshot.version_token}:{a.page_index}'.encode())
        return str(path), files
    async def remote_images_match(self, snapshot, files):
        return self.deep_match


def snap(kind=WorkType.ILLUST):
    novel = kind == WorkType.NOVEL
    return RemoteSnapshot(pixiv_id=42, work_type=kind, title='work', author_id=1,
                          author_name='author', version_token='a'*64, text_content='body' if novel else None,
                          assets=[RemoteAsset(page_index=i+int(novel), filename=f'novel-{i}.jpg' if novel else f'{i}.jpg',
                                              url=f'https://example.invalid/{i}.jpg') for i in range(3)])


@pytest.fixture
async def system(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as conn:
        await conn.run_sync(V10Base.metadata.create_all)
        await conn.execute(text('INSERT INTO schema_version(id,version) VALUES (1,10)'))
    sessions = async_sessionmaker(engine)
    redis = fakeredis.aioredis.FakeRedis()
    client = Client()
    client.snapshot = snap()
    materializer = Materializer(tmp_path)
    storage = TransparentStorage(tmp_path)
    queue = CompressionQueue(redis)
    compression = CompressionService(sessions, queue, storage)
    service = ArchiveService(sessions, redis, client, materializer, storage, compression, primary=True)
    yield SimpleNamespace(service=service, client=client, materializer=materializer, sessions=sessions,
                          queue=queue, compression=compression, redis=redis, storage=storage)
    await redis.aclose()
    await engine.dispose()


async def versions(system):
    async with system.sessions() as session:
        return list((await session.scalars(select(WorkVersion).order_by(WorkVersion.version_num))).all())


async def test_archive_skip_then_recheck_update(system):
    a = await system.service.archive('illust', 42)
    assert (a.outcome, a.version_no, a.compression_queued) == ('archived', 1, 2)
    b = await system.service.archive('illust', 42)
    assert b.outcome == 'already_archived' and b.version_id == a.version_id
    assert system.client.calls == system.materializer.calls == 1
    c = await system.service.archive('illust', 42, recheck=True)
    assert c.outcome == 'unchanged' and system.materializer.calls == 1
    system.client.snapshot.version_token = 'b'*64
    d = await system.service.archive('illust', 42, recheck=True)
    assert d.outcome == 'updated' and d.version_no == 2 and d.compression_queued == 2
    v = await versions(system)
    assert len(v) == 2 and Path(v[0].storage_path, '0.jpg').read_bytes().startswith(b'a'*64)
    assert (await system.queue.status())['normal'] == 4


async def test_missing_file_and_partial_registration(system):
    await system.service.archive('illust',42)
    v, = await versions(system)
    Path(v.storage_path, '1.jpg').unlink()
    b = await system.service.archive('illust',42)
    assert b.outcome == 'needs_repair' and system.client.calls == 1
    assert len(await versions(system)) == 1


async def test_primary_only_remote_denial(system):
    await system.service.archive('illust',42)
    aux = ArchiveService(system.sessions, system.redis, system.client, system.materializer,
                         system.storage, system.compression, primary=False)
    with pytest.raises(PrimaryArchiveRequired):
        await aux.archive('illust',42,recheck=True)
    system.client.error = PixivRestrictedError('restricted')
    with pytest.raises(PixivRestrictedError):
        await system.service.archive('illust',42,recheck=True)
    b = await system.service.archive('illust',42)
    assert b.outcome == 'status_requires_recheck' and b.status == 'private'
    system.client.error = None
    c = await system.service.archive('illust',42,recheck=True)
    assert c.outcome == 'unchanged' and c.status == 'active'


async def test_failed_download_and_queue_failure(system, monkeypatch):
    system.materializer.fail = True
    with pytest.raises(OSError):
        await system.service.archive('illust',42)
    assert not await versions(system)
    assert (await system.queue.status())['normal'] == 0
    system.materializer.fail = False
    async def broken(_):
        raise ConnectionError('queue down')
    monkeypatch.setattr(system.compression, 'enqueue_version', broken)
    a = await system.service.archive('illust',42)
    assert a.outcome == 'archived' and a.compression_deferred
    assert len(await versions(system)) == 1


async def test_failed_commit_preserves_candidate(system, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    async def broken(self):
        raise RuntimeError('commit failed')
    with monkeypatch.context() as m:
        m.setattr(AsyncSession, 'commit', broken)
        with pytest.raises(RuntimeError, match='commit failed'):
            await system.service.archive('illust',42)
    assert not await versions(system)
    assert (await system.queue.status())['normal'] == 0
    assert system.materializer.version_dir(WorkType.ILLUST,42,1).exists()
    with pytest.raises(ArchiveStorageError, match='Unreconciled'):
        await system.service.archive('illust',42)


async def test_novel_inline_downgrade_preserved(system):
    system.client.snapshot = snap(WorkType.NOVEL)
    a = await system.service.archive('novel',42)
    assert a.outcome == 'archived' and a.compression_queued == 0
    system.client.snapshot.version_token = 'b'*64
    system.client.snapshot.assets = system.client.snapshot.assets[:1]
    b = await system.service.archive('novel',42,recheck=True)
    assert b.outcome == 'inline_images_deferred' and system.materializer.calls == 1
    system.client.snapshot = snap(WorkType.NOVEL)
    system.client.snapshot.version_token = 'c'*64
    system.materializer.partial = True
    c = await system.service.archive('novel',42,recheck=True)
    assert c.outcome == 'inline_images_deferred'
    assert not system.materializer.version_dir(WorkType.NOVEL,42,2).exists()
    assert len(await versions(system)) == 1
    system.materializer.partial = False
    d = await system.service.archive('novel',42,recheck=True)
    assert d.outcome == 'updated' and len(await versions(system)) == 2


async def test_deep_recheck_byte_update_same_token(system):
    a = await system.service.archive('illust',42)
    system.service.deep_image_check = True
    system.materializer.deep_match = False
    b = await system.service.archive('illust',42,recheck=True)
    assert b.outcome == 'updated' and b.version_no == 2
    assert len(await versions(system)) == 2


async def test_legacy_hashless_file_skip(system):
    await system.service.archive('illust',42)
    async with system.sessions() as s:
        f = (await s.scalars(select(WorkVersionFile).where(WorkVersionFile.page_index==1))).one()
        f.file_hash = None
        await s.commit()
    b = await system.service.archive('illust',42)
    assert b.outcome == 'already_archived' and system.client.calls == 1


async def test_concurrent_requests_publish_one_version(system):
    import asyncio
    original = system.materializer.materialize
    started, finish = asyncio.Event(), asyncio.Event()
    async def slow(snapshot, version):
        started.set()
        await finish.wait()
        return await original(snapshot, version)
    system.materializer.materialize = slow
    first = asyncio.create_task(system.service.archive('illust',42))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(system.service.archive('manga',42))
    await asyncio.sleep(0.05)
    finish.set()
    a, b = await asyncio.gather(first, second)
    assert {a.outcome,b.outcome} == {'archived','already_archived'}
    assert a.version_id == b.version_id and system.client.calls == 1
    assert len(await versions(system)) == 1
