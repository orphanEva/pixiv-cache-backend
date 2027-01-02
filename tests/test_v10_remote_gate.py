"""Remote pauses never become credential failures or silently clear protection."""
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import fakeredis.aioredis
import httpx
import pytest
import requests

from app.clients.pixivpy_client import PixivPyClient, _PixivHTTPError
from app.core.errors import PixivRemotePausedError, PixivAuthenticationUnavailableError, PixivAuthenticationError, PixivRateLimitedError
from app.core.pixiv_rate_limit import PixivRateLimiter
from app.v10_app import create_app
from test_v10_runtime import system, enqueue
from test_v10_boot import config


def limiter_for(redis, account=None):
    adapter=config().adapter_settings()
    return PixivRateLimiter(redis,credential='v10-primary:10',account_id=account,
        shared_identity='v10-primary:10',interval_seconds=.01,settings=adapter)


@pytest.mark.parametrize('preexisting',[True,False])
async def test_challenge_never_creates_auth_failure(preexisting):
    r=fakeredis.aioredis.FakeRedis(decode_responses=True)
    limiter=limiter_for(r,'11')
    client=PixivPyClient(rate_limiter=limiter,refresh_token='test-helper-token',
                         expected_user_id='11',public_only=True,settings=config().adapter_settings())
    response=requests.Response()
    response.status_code=403
    response.headers['cf-mitigated']='challenge'
    client.api.auth=Mock(side_effect=_PixivHTTPError(response))
    try:
        if preexisting:await limiter.pause('challenge')
        with pytest.raises(PixivRemotePausedError):
            await client.get_authenticated_user_id()
        assert client.api.auth.call_count==(0 if preexisting else 1)
        assert await limiter.auth_retry_after()==0
        assert (await limiter.status())['reason']=='challenge'
    finally:
        client.api.requests.close()
        await r.aclose()


async def test_429_does_not_become_auth_cooldown():
    r=fakeredis.aioredis.FakeRedis(decode_responses=True)
    limiter=limiter_for(r,'11')
    client=PixivPyClient(rate_limiter=limiter,refresh_token='test-helper-token',
                         expected_user_id='11',public_only=True,settings=config().adapter_settings())
    response=requests.Response()
    response.status_code=429
    client.api.auth=Mock(side_effect=_PixivHTTPError(response))
    try:
        with pytest.raises(PixivRateLimitedError):await client.get_authenticated_user_id()
        assert await limiter.auth_retry_after()==0
        assert (await limiter.status())['shared_cooldown_ms']>0
    finally:
        client.api.requests.close()
        await r.aclose()


async def test_challenge_stops_remote_claims_not_compression_and_explicit_ack(system):
    s=system
    limiter=limiter_for(s.redis)
    s.client.rate_limiter=limiter
    await s.r.set_sync_paused(False)
    await s.r.set_compression_paused(False)
    await enqueue(s)
    await limiter.pause('challenge')
    assert await s.r.sync_tick()==0
    assert await s.r.consumer_tick() is None
    assert await s.r.archive_tick() is None
    assert await s.r.profile_backfill_tick() is None
    assert (await s.aq.status())['queued']==1
    s.r.compression.run_one=AsyncMock(return_value='reclaimed')
    assert await s.r.compression_tick()=='reclaimed'
    assert not await s.r.control.paused()
    app=create_app(s.r,api_key='a'*32,start_workers=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test',headers={'X-API-Key':'a'*32}) as c:
        status=(await c.get('/api/sync/status')).json()
        assert status['sync_state']=='challenge_paused'
        assert status['remote_requests']['reason']=='challenge'
        assert (await c.post('/api/sync/resume')).status_code==409
        path='/api/sync/remote/acknowledge'
        assert (await c.post(path,json={'reason':'challenge','reviewed':True})).status_code==409
        await s.r.set_sync_paused(True)
        assert (await c.post(path,json={'reason':'challenge','reviewed':False})).status_code==409
        assert (await c.post(path,json={'reason':'operator_pause','reviewed':True})).status_code==409
        await limiter.penalize('5')
        # Acknowledgment changes only the local manual latch.
        result=await c.post(path,json={'reason':'challenge','reviewed':True})
        assert result.status_code==200
        assert result.json()['state']=='cooldown'
        assert result.json()['shared_cooldown_ms']>0
        assert await s.r.control.paused()
        assert (await c.post('/api/sync/resume')).status_code==200
        assert (await c.get('/api/sync/status')).json()['sync_state']=='rate_limited'
        assert await s.r.consumer_tick() is None
        assert s.client.calls==0


async def test_redis_account_cooldowns_visible_for_primary_and_helper(system):
    s=system
    primary=limiter_for(s.redis)
    helper=limiter_for(s.redis,'11')
    s.client.rate_limiter=primary
    s.r.archive_worker.auxiliary=SimpleNamespace(
        slots=[SimpleNamespace(account_id='11',archive=SimpleNamespace(client=SimpleNamespace(rate_limiter=helper)),retry_after=0)],
        status=lambda:dict(configured=1,busy=0,auth_cooldown=0))
    await primary.mark_auth_failure()
    await helper.mark_auth_failure()
    await s.r.set_sync_paused(False)
    status=await s.r.status()
    assert status['sync_state']=='auth_cooldown'
    assert status['primary_auth_cooldown']>0
    assert status['auxiliary_accounts']['auth_cooldown']==1
    monitor=await s.r.monitoring()
    assert all(a['auth_cooldown']>0 for a in monitor['accounts'])


@pytest.mark.parametrize('error,paused',[(PixivAuthenticationUnavailableError('temporary'),False),(PixivAuthenticationError('credential rejected'),True)])
async def test_transient_auth_not_global_manual_pause_but_real_failure_is(system,error,paused):
    s=system
    await s.r.set_sync_paused(False)
    s.client.get_authenticated_user_id=AsyncMock(side_effect=error)
    await s.r.sync_tick()
    assert await s.r.control.paused() is paused
    assert (await s.r.control.reason())==('authentication_failed' if paused else None)


async def test_primary_auth_cooldown_does_not_block_public_enqueue(system):
    from app.queues.v10_public_tasks import PublicTaskQueue
    s=system
    primary=limiter_for(s.redis)
    s.client.rate_limiter=primary
    s.r.public_tasks=PublicTaskQueue(s.redis)
    await s.r.set_sync_paused(False)
    await primary.mark_auth_failure()
    s.r.sync.due=AsyncMock(return_value=[1,2])
    s.r.sync.classify=AsyncMock(side_effect=['primary','public'])
    s.r.sync.step=AsyncMock()
    assert await s.r.sync_tick()==1
    assert (await s.r.public_tasks.status())['queued']==1
    s.r.sync.step.assert_not_awaited()
    assert not await s.r.control.paused()
