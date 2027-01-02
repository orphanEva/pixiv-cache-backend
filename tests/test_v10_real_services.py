"""Optional CI-only acceptance against freshly provisioned MySQL and Redis."""
import hashlib
import os
from pathlib import Path

import httpx
import pytest

from app.core.v10_config import V10Settings
from app.models.work import WorkType
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile
from app.schemas.pixiv import RemoteSnapshot
from app.v10_boot import build_app

pytestmark = pytest.mark.skipif(
    os.getenv('V10_CI_REAL_SERVICES') != '1',
    reason='Requires disposable CI MySQL and Redis services',
)


@pytest.mark.asyncio
async def test_real_v10_schema_queue_binding_and_media(tmp_path,monkeypatch):
    # Fixed local CI endpoints, never use arbitrary environment DB URLs.
    root=tmp_path/'archive'
    root.mkdir()
    (root/'.pixiv-v10-volume').write_text('ci-test-deployment-001\n')
    original=os.path.ismount
    monkeypatch.setattr(os.path,'ismount',lambda p:Path(p)==root or original(p))
    settings=V10Settings(
        _env_file=None,
        database_url='mysql+asyncmy://root:test-in-ci-only@127.0.0.1:3306/pixiv_archive_v2?charset=utf8mb4',
        redis_url='redis://127.0.0.1:6379/10',
        deployment_id='ci-test-deployment-001',api_key='a'*32,
        main_account_id='10',refresh_token='offline-ci-placeholder',
        auxiliary_accounts=[{'user_id':str(i),'refresh_token':f'offline-ci-helper-{i}'} for i in range(11,15)],
        archive_workers=5,storage_root=root,mount_point=root,
        enable_sync=False,enable_compression=False,reclaim_originals=False,
    )
    app=build_app(settings)
    runtime=app.state.runtime
    async def no_remote(*args,**kwargs):
        raise AssertionError('CI read-only acceptance must never access Pixiv')
    monkeypatch.setattr(runtime.archive_worker.client,'get_authenticated_user_id',no_remote)
    async with app.router.lifespan_context(app):
        async with runtime.sessions() as s:
            repo=ArchiveRepository(s)
            await repo.assert_schema()
            folder=root/'novel/7/versions/1'
            folder.mkdir(parents=True)
            body=b'CI novel body'
            (folder/'novel.txt').write_bytes(body)
            await repo.register_version(
                RemoteSnapshot(pixiv_id=7,work_type=WorkType.NOVEL,author_id=55,
                               author_name='CI author',title='CI title',version_token='a'*64),
                expected_version=None,storage_path=str(folder),
                files=[RegisteredFile(0,'novel_txt','novel.txt',len(body),hashlib.sha256(body).hexdigest())])
            await s.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test',headers={'X-API-Key':'a'*32}) as client:
            assert (await client.get('/health/ready')).status_code==200
            assert (await client.get('/api/sync/status')).json()['sync_paused']
            assert (await client.post('/api/sync/resume')).status_code==409
            works=(await client.get('/api/library/works?kind=novel')).json()['items']
            assert len(works)==1 and works[0]['pixiv_id']=='7'
            assert (await client.get('/api/library/novels/7/body')).content==body
