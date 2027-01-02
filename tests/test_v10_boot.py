"""Deployment assembly tests with real client constructors, isolated fake services."""
import os
from pathlib import Path

import fakeredis.aioredis
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.v10_config import V10Settings
from app.core.v10_mount import ArchiveMount
from app.core.errors import ArchiveStorageError
from app.models.v10 import V10Base
from app.v10_boot import build_app, verify_redis
from app.services.v10_runtime import BINDING_KEY

def config(**kwargs):
    base=dict(database_url='mysql+asyncmy://pixiv:x@localhost/pixiv_archive_v2',
              redis_url='redis://localhost:6379/10',deployment_id='deployment-test-1234',
              api_key='a'*32,main_account_id='10',refresh_token='test-token')
    return V10Settings(_env_file=None,**(base|kwargs))

@pytest.mark.parametrize('key,value',[
    ('database_url','mysql+asyncmy://user:x@localhost/pixiv_archive'),
    ('database_url','sqlite:///test'),
    ('database_url','mysql+asyncmy://user:x@localhost/pixiv_archive_v2?db=pixiv_archive'),
    ('redis_url','redis://localhost/0'),
    ('redis_url','redis://localhost/10?db=0'),
    ('redis_url','redis://localhost'),
    ('mount_point','/'),
    ('api_key','short'),
    ('request_interval_seconds',0),
    ('compression_workers',12),
    ('deployment_id','short'),
    ('reclaim_originals',True),
    ('enable_secondary_images',True),
])
def test_invalid_config(key,value):
    overrides={key:value}
    if key=='compression_workers':overrides['codec_threads']=4
    with pytest.raises(ValidationError):config(**overrides)

def test_migrate_config_no_old_env(monkeypatch,tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path/'.env').write_text('PIXIV_REQUEST_INTERVAL_SECONDS=0\nPIXIV_RATE_LIMIT_PREFIX=old\n')
    monkeypatch.setenv('PIXIV_PRIMARY_USER_ID','999')
    cfg=config()
    assert cfg.adapter_settings().pixiv_primary_user_id=='10'
    assert cfg.adapter_settings().pixiv_rate_limit_prefix=='pixiv:v10:rate'
    assert cfg.request_interval_seconds==2
    assert not cfg.enable_sync and not cfg.enable_compression and not cfg.enable_secondary_images
    assert 'test-token' not in repr(cfg)

@pytest.fixture
def volume(tmp_path,monkeypatch):
    root=tmp_path/'archive'
    root.mkdir()
    (root/'.pixiv-v10-volume').write_text('deployment-test-1234\n')
    original=os.path.ismount
    monkeypatch.setattr(os.path,'ismount',lambda p: Path(p)==root or original(p))
    return root

def test_volume_marker(volume):
    guard=ArchiveMount.verify(volume,volume,'deployment-test-1234')
    (volume/'.pixiv-v10-volume').unlink()
    with pytest.raises(ArchiveStorageError):guard.check()
    (volume/'other').write_text('deployment-test-1234')
    (volume/'.pixiv-v10-volume').symlink_to(volume/'other')
    with pytest.raises(ArchiveStorageError):guard.check()

@pytest.mark.parametrize('dirty',[False,True])
async def test_boot_isolated(volume,monkeypatch,dirty):
    # If any V9 global gets loaded by reused adapters, the test fails.
    def broken():
        raise AssertionError('V9 global settings accessed')
    for mod in ('app.core.pixiv_rate_limit','app.clients.pixivpy_client',
                'app.clients.pixiv_web_client','app.storage.local_storage'):
        monkeypatch.setattr(mod+'.get_settings',broken)
    for key in ('ALL_PROXY','HTTP_PROXY','HTTPS_PROXY','all_proxy','http_proxy','https_proxy'):
        monkeypatch.delenv(key,raising=False)
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    async with engine.begin() as c:
        await c.run_sync(V10Base.metadata.create_all)
        await c.execute(text('INSERT INTO schema_version(id,version) VALUES(1,10)'))
    queue=fakeredis.aioredis.FakeRedis(decode_responses=True)
    if dirty:await queue.set('legacy:job','keep')
    checked=[]
    async def check(r):checked.append(r)
    app=build_app(config(storage_root=volume,mount_point=volume,auxiliary_accounts=[
            {'user_id':str(i),'refresh_token':f'helper-token-{i}'} for i in range(11,15)]),
        engine_factory=lambda *a,**k:engine,redis_factory=lambda *a,**k:queue,verify_queue=check)
    runtime=app.state.runtime
    client=runtime.archive_worker.client
    assert client.rate_limiter is client.web.rate_limiter is runtime.archive_worker.archive.materializer.rate_limiter
    assert client.rate_limiter.key.startswith('pixiv:v10:rate:')
    slots=runtime.archive_worker.auxiliary.slots
    assert len(slots)==4
    assert runtime.profiles.auxiliary is runtime.sync.auxiliary is runtime.archive_worker.auxiliary
    assert all(x.archive.client.rate_limiter.global_key==client.rate_limiter.global_key for x in slots)
    assert len({x.archive.client.rate_limiter.auth_key() for x in slots})==4
    async def no_remote(*a,**k):raise AssertionError('Unexpected remote call')
    monkeypatch.setattr(client,'get_authenticated_user_id',no_remote)
    if dirty:
        with pytest.raises(RuntimeError,match='Redis must be empty'):
            async with app.router.lifespan_context(app):pass
        assert await queue.get('legacy:job')=='keep'
        assert not await queue.get(BINDING_KEY)
        await queue.aclose()
        return
    async with app.router.lifespan_context(app):
        assert checked==[queue]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test',headers={'X-API-Key':'a'*32}) as http:
            assert (await http.get('/health/ready')).status_code==200
            assert (await http.get('/api/sync/status')).json()['sync_paused']
            assert (await http.post('/api/sync/resume')).status_code==409
            assert (await http.post('/api/compression/resume')).status_code==409
            assert (await http.get('/api/library/works?kind=illust')).json()['items']==[]
            assert await runtime.sync_tick()==0
            assert await runtime.archive_tick() is None
            assert await queue.get(BINDING_KEY)

@pytest.mark.parametrize('aof,status,policy,ok',[
    (1,'ok','noeviction',True),(0,'ok','noeviction',False),
    (1,'err','noeviction',False),(1,'ok','allkeys-lru',False)])
async def test_redis_guards(aof,status,policy,ok):
    class Redis:
        async def ping(self):return True
        async def info(self,section):return {'aof_enabled':aof,'aof_last_write_status':status}
        async def config_get(self,key):return {key:policy}
    if ok:await verify_redis(Redis())
    else:
        with pytest.raises(RuntimeError):await verify_redis(Redis())

@pytest.mark.parametrize('secondary',[False,True])
async def test_reclaim_real_codec_probe_blocks_start(volume,monkeypatch,secondary):
    for key in ('ALL_PROXY','HTTP_PROXY','HTTPS_PROXY','all_proxy','http_proxy','https_proxy'):
        monkeypatch.delenv(key,raising=False)
    monkeypatch.setattr('app.v10_boot.shutil.which',lambda name:'/fake/'+name)
    def reject(codec):raise RuntimeError('codec probe failed')
    monkeypatch.setattr('app.v10_boot.verify_codec',reject)
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    queue=fakeredis.aioredis.FakeRedis(decode_responses=True)
    async def check(r):pass
    app=build_app(config(storage_root=volume,mount_point=volume,enable_compression=True,reclaim_originals=True,enable_secondary_images=secondary),
        engine_factory=lambda *a,**k:engine,redis_factory=lambda *a,**k:queue,verify_queue=check)
    with pytest.raises(RuntimeError,match='codec probe failed'):
        async with app.router.lifespan_context(app):pass
    assert not await queue.get(BINDING_KEY)
    await queue.aclose()

def test_secondary_images_requires_reclaim():
    with pytest.raises(ValidationError):
        config(enable_secondary_images=True,enable_compression=True)
    cfg=config(enable_secondary_images=True,enable_compression=True,reclaim_originals=True)
    assert cfg.disk_policy().secondary_images_ready
    assert not config().disk_policy().secondary_images_ready
