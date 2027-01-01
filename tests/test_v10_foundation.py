from __future__ import annotations
import hashlib
import io
import json
from pathlib import Path
import zlib

from PIL import Image, PngImagePlugin, ImageCms
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.models.v10 import V10Base, Author, WorkVersion, WorkVersionFile, Series, SeriesMember
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile, V10Conflict
from app.schemas.pixiv import RemoteSnapshot
from app.models.work import WorkType
from app.storage.png_metadata import chunks, extract, restore, pixel_hash
from app.storage.transparent_storage import Asset, TransparentStorage


class TestCodec:
    __test__ = False
    """Deterministic reversible stub. Not real libjxl or a compression benchmark."""
    def __init__(self, *, corrupt=False):
        self.corrupt = corrupt

    def encode(self, source, destination, *, png, effort):
        destination.write_bytes(zlib.compress(source.read_bytes(), 9))

    def decode(self, source, destination):
        data = zlib.decompress(source.read_bytes())
        if self.corrupt:
            data = b'invalid'
        destination.write_bytes(data)


def make_png(path, *, metadata=True):
    # Compress poorly on purpose to exercise publication with a stub codec.
    im = Image.new('RGBA', (256, 256), (21, 34, 55, 121))
    info = PngImagePlugin.PngInfo()
    info.add_text('Software', 'example')
    info.add_text('parameters', 'example metadata')
    kwargs = {'pnginfo': info, 'dpi': (150, 150), 'icc_profile': ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()} if metadata else {}
    im.save(path, compress_level=0, **kwargs)


def asset_for(path, **kwargs):
    data = path.read_bytes()
    return Asset(path.parent, path.name, hashlib.sha256(data).hexdigest(), len(data), 'illust', 'image', kwargs.get('page_index', 1), kwargs.get('page_count', 3))


def test_png_rebuild_exact_metadata(tmp_path):
    raw = tmp_path / '1.png'
    make_png(raw)
    original = raw.read_bytes()
    m = extract(original)
    # Simulate djxl stripping metadata and adding an unrelated DPI.
    b = io.BytesIO()
    with Image.open(raw) as im:
        Image.frombytes(im.mode, im.size, im.tobytes()).save(b, format="PNG", dpi=(72,72))
    recovered = restore(b.getvalue(), m)
    assert original != recovered
    assert pixel_hash(original, 'RGBA') == pixel_hash(recovered, 'RGBA')
    assert [x for x in chunks(original) if x[0] != b'IDAT'] == [x for x in chunks(recovered) if x[0] != b'IDAT']


def test_png_compress_publish_and_retry(tmp_path):
    p = tmp_path/'1.png'
    make_png(p)
    asset = asset_for(p)
    original = p.read_bytes()
    storage = TransparentStorage(tmp_path, TestCodec())
    assert storage.compress(asset) == 'compressed'
    assert p.exists() and storage.verify(asset)
    assert storage.compress(asset, remove_original=True) == 'already_compressed'
    assert not p.exists()
    assert storage.available([asset])
    assert pixel_hash(storage.read(asset), 'RGBA') == pixel_hash(original, 'RGBA')
    assert storage.verify(asset)
    manifest = json.loads((tmp_path/'storage_manifest.json').read_text())
    assert manifest['files']['1.png']['original_hash'] == asset.original_hash
    assert manifest['files']['1.png']['codec'] == 'jxl_png'
    assert storage.compress(asset, remove_original=True) == 'already_compressed'
    (tmp_path/'1.png.jxl').write_bytes(b'corrupted')
    assert not storage.verify(asset)
    assert not storage.available([asset])
    with pytest.raises(ValueError):
        storage.read(asset)


def test_no_delete_on_bad_roundtrip(tmp_path):
    p = tmp_path/'1.png'
    make_png(p)
    a = asset_for(p)
    with pytest.raises(Exception):
        TransparentStorage(tmp_path, TestCodec(corrupt=True)).compress(a, remove_original=True)
    assert p.exists()
    assert not (tmp_path/'storage_manifest.json').exists()


def test_unsupported_palette_and_first_page(tmp_path):
    p = tmp_path/'1.png'
    Image.new('P',(256,256),0).save(p)
    s = TransparentStorage(tmp_path, TestCodec())
    assert s.compress(asset_for(p, page_index=0), remove_original=True) == 'ineligible'
    assert s.compress(asset_for(p), remove_original=True) == 'unsupported_png'
    assert p.exists()


def test_jpeg_exact_and_path_escape(tmp_path):
    p = tmp_path/'1.jpg'
    b = io.BytesIO()
    Image.new('RGB',(128,128)).save(b,format='JPEG')
    # Valid JPEG with trailing bytes to force a measurable stub saving.
    p.write_bytes(b.getvalue()+b'a'*100000)
    original = p.read_bytes()
    a = asset_for(p)
    s = TransparentStorage(tmp_path, TestCodec())
    assert s.compress(a, remove_original=True) == 'compressed'
    assert not p.exists() and s.read(a) == original
    with pytest.raises(ValueError):
        s.read(Asset(tmp_path, '../secret.jpg', a.original_hash, a.original_size, 'illust','image',1,3))


def test_manifest_failure_preserves_raw(tmp_path, monkeypatch):
    p = tmp_path/'1.png'
    make_png(p)
    a = asset_for(p)
    from app.storage import transparent_storage as mod
    original = mod.atomic_bytes
    def broken(path,data):
        if path.name == mod.MANIFEST:
            raise OSError('simulated crash before manifest publication')
        original(path,data)
    monkeypatch.setattr(mod,'atomic_bytes',broken)
    s = TransparentStorage(tmp_path, TestCodec())
    with pytest.raises(OSError):
        s.compress(a, remove_original=True)
    assert p.exists()
    monkeypatch.setattr(mod,'atomic_bytes',original)
    assert s.compress(a, remove_original=True) == 'compressed'
    assert not p.exists() and s.verify(a)


def test_v10_table_contract():
    import re
    ddl = Path('sql/schema_v10.sql').read_text()
    tables = V10Base.metadata.tables
    expected = {}
    for name, body in re.findall(r'CREATE TABLE (\w+) \(\n(.*?)\n\) ENGINE', ddl, re.S):
        expected[name] = {x.strip().split()[0] for x in body.splitlines() if x.strip().split()[0] not in {'KEY','UNIQUE','PRIMARY','CONSTRAINT'}}
    assert set(tables) == set(expected)
    for name, fields in expected.items():
        assert set(tables[name].columns.keys()) == fields
    assert 'raw_meta' not in tables['works'].columns and 'novel_content' not in tables['work_versions'].columns


@pytest.mark.asyncio
async def test_repository_identity_version_and_counts(tmp_path):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    @event.listens_for(engine.sync_engine, 'connect')
    def fk(conn, record):
        conn.execute('PRAGMA foreign_keys=ON')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(V10Base.metadata.create_all)
            await conn.execute(text('INSERT INTO schema_version(id,version) VALUES (1,10)'))
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            repo = ArchiveRepository(s)
            await repo.assert_schema()
            await repo.author('42', name='first', discovery_type='direct_follow')
            await repo.author('42', name='updated', discovery_type='related_bookmark')
            sha = hashlib.sha256(b'hello').hexdigest()
            args = dict(pixiv_id=99, title='title', author_id=42, author_name='updated', version_token='a'*64, tags=[{'name':'test'}])
            n = RemoteSnapshot(work_type=WorkType.NOVEL, text_content='hello', series_id='7', series_order=2, **args)
            im = RemoteSnapshot(work_type=WorkType.ILLUST, series_id='7', series_order=1, **args)
            body = [RegisteredFile(0,'novel_txt','novel.txt',5,sha)]
            images = [RegisteredFile(0,'image','0.jpg',5,sha)]
            nwork,nv = await repo.register_version(n,expected_version=None,storage_path=str(tmp_path/'n1'),files=body)
            iwork,iv = await repo.register_version(im,expected_version=None,storage_path=str(tmp_path/'i1'),files=images)
            assert nwork.id != iwork.id
            assert (await repo.current(nwork)).id == nv.id
            assert (await repo.current(iwork)).id == iv.id
            await s.commit()
            n.version_token = 'b'*64
            _,nv2 = await repo.register_version(n,expected_version=1,storage_path=str(tmp_path/'n2'),files=body)
            await s.commit()
            assert nv2.version_num == 2 and (await repo.version(nwork.id,1)).id == nv.id
            assert len(await repo.files(nv.id)) == 1
            a = (await s.execute(select(Author).where(Author.id=='42'))).scalar_one()
            assert (a.local_novel_count,a.local_illust_count,a.local_novel_series_count,a.local_manga_series_count)==(1,1,1,1)
            assert a.discovery_type=='direct_follow'
            assert len((await s.scalars(select(Series))).all()) == 2
            assert len((await s.scalars(select(SeriesMember))).all()) == 2
            with pytest.raises(V10Conflict):
                await repo.register_version(n,expected_version=1,storage_path=str(tmp_path/'wrong'),files=body)
            await s.rollback()
    finally:
        await engine.dispose()
