"""Regression fences for the retired runtime and the new operator entrypoints."""
from pathlib import Path
import json

import httpx
import pytest
from fastapi import FastAPI

from app.api.v10_control import make_control_router
from app.api.v10_library import make_library_router
from scripts.check_v10_config import main

ROOT = Path(__file__).resolve().parents[1]


def test_single_v10_deployment_and_removed_services():
    assert (ROOT/'Dockerfile').read_text() == (ROOT/'Dockerfile.v10').read_text()
    assert (ROOT/'docker-compose.yml').read_text() == (ROOT/'docker-compose.v10.yml').read_text()
    assert 'app.v10_boot:create_production_app' in (ROOT/'Dockerfile').read_text()
    assert 'env_file: .env.v10' in (ROOT/'docker-compose.yml').read_text()
    for name in ('app/main.py','app/api/account_migrations.py','app/api/media_jobs.py',
                 'app/services/source_sync.py','app/services/work_sources.py',
                 'app/maintenance/backup.py','app/db/session.py','scripts/run_services.py'):
        assert not (ROOT/name).exists()


def test_configuration_four_helpers_and_no_secret_output(tmp_path,capsys):
    path = tmp_path/'settings'
    path.write_text(
        'V10_DATABASE_URL=mysql+asyncmy://pixiv:private-db-password@localhost/pixiv_archive_v2\n'
        'V10_REDIS_URL=redis://:private-redis-password@localhost/10\n'
        'V10_DEPLOYMENT_ID=test-deployment-123\n'
        'V10_API_KEY='+'a'*32+'\n'
        'V10_MAIN_ACCOUNT_ID=10\nV10_REFRESH_TOKEN=private-main-token\n'
        'V10_AUXILIARY_ACCOUNTS='+json.dumps(
            [{'user_id':str(i),'refresh_token':f'private-aux-token-{i}'} for i in range(11,15)])+'\n'
        'V10_ARCHIVE_WORKERS=5\n',
    )
    assert main(['--env-file',str(path)]) == 0
    out = capsys.readouterr().out
    assert '"account_count": 5' in out and '"archive_workers": 5' in out
    assert '"sync_enabled": false' in out and '"reclaim_enabled": false' in out
    assert 'private-' not in out and 'a'*32 not in out
    path.write_text(path.read_text()+'V10_AUXILIARY_ACCOUNTS=private-invalid-json\n')
    assert main(['--env-file',str(path)]) == 2
    assert 'private-' not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_control_and_library_auth_boundary():
    app = FastAPI()
    app.include_router(make_control_router(None,'a'*32))
    app.include_router(make_library_router(None,'a'*32))
    paths = set(app.openapi()["paths"])
    assert '/api/auth/check' in paths
    assert '/api/sync/pause' in paths
    assert '/api/compression/status' in paths
    assert not any(p.startswith(('/api/account-migrations','/api/sync/sources',
                                 '/api/media-jobs','/api/admin/')) for p in paths)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        assert (await client.get('/api/auth/check')).status_code==401
        assert (await client.get('/api/auth/check',headers={'X-API-Key':'a'*32})).json()=={'authenticated':True}
        assert (await client.get('/api/library/works?kind=novel')).status_code==401
        assert (await client.get('/api/sync/status')).status_code==401


def test_documented_v10_http_contract_and_openapi_security():
    # An explicit allowlist prevents obsolete APIs being mounted accidentally.
    app=FastAPI()
    app.include_router(make_control_router(None,'a'*32))
    app.include_router(make_library_router(None,'a'*32))
    spec=app.openapi()
    expected={
        '/api/auth/check':{'get'},
        '/api/monitor':{'get'},
        '/api/sync/status':{'get'},
        '/api/sync/pause':{'post'},
        '/api/sync/resume':{'post'},
        '/api/sync/remote/acknowledge':{'post'},
        '/api/sync/authors/{author_id}':{'get'},
        '/api/sync/authors/{author_id}/{restrict}':{'patch'},
        '/api/resources':{'get'},
        '/api/resources/requeue':{'post'},
        '/api/resources/repair/{kind}/{pixiv_id}':{'post'},
        '/api/compression/status':{'get'},
        '/api/compression/pause':{'post'},
        '/api/compression/resume':{'post'},
        '/api/compression/audit':{'get'},
        '/api/compression/failures':{'get'},
        '/api/compression/failures/{file_id}/retry':{'post'},
        '/api/library/works':{'get'},
        '/api/library/series':{'get'},
        '/api/library/series/{kind}/{pixiv_id}':{'get'},
        '/api/library/authors':{'get'},
        '/api/library/authors/{author_id}':{'get'},
        '/api/library/tags':{'get'},
        '/api/library/stats':{'get'},
        '/api/library/stats/storage':{'get'},
        '/api/library/authors/{author_id}/avatar':{'get'},
        '/api/library/works/{kind}/{pixiv_id}':{'get'},
        '/api/library/works/{kind}/{pixiv_id}/history':{'get'},
        '/api/library/novels/{pixiv_id}/body':{'get'},
        '/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}':{'get','head'},
    }
    assert {p:set(ops) for p,ops in spec['paths'].items()}==expected
    scheme=spec['components']['securitySchemes']['LocalAPIKey']
    assert scheme=={'type':'apiKey','in':'header','name':'X-API-Key'}
    for ops in spec['paths'].values():
        for operation in ops.values():
            assert operation['security']==[{'LocalAPIKey':[]}]
            assert len(operation['tags'])==1
