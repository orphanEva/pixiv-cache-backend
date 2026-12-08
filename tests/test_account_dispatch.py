from types import SimpleNamespace
from app.clients.account_client_pool import profiles, require_public_work
from app.core.errors import PrimaryArchiveRequired, PixivRestrictedError
from app.models.work import SyncSourceType, SyncRestrict
from app.workers.account_dispatch import public_sources
import pytest
import fakeredis.aioredis
from app.core.config import get_settings
from app.core.pixiv_rate_limit import PixivRateLimiter


def test_profiles_and_public_guard():
    settings=SimpleNamespace(pixiv_account_count=1,pixiv_primary_user_id='1',pixiv_refresh_token='main',pixiv_request_interval_seconds=2)
    env={'PIXIV_ACCOUNT_1_USER_ID':'2','PIXIV_ACCOUNT_1_REFRESH_TOKEN':'helper'}
    p=profiles(settings,env)[0]
    assert p.user_id=='2' and 'helper' not in repr(p)
    with pytest.raises(ValueError):
        profiles(settings,{**env,'PIXIV_ACCOUNT_1_USER_ID':'1'})
    require_public_work({'restrict':0,'visible':True})
    for detail in ({},{'visible':True},{'restrict':1,'visible':True}):
        with pytest.raises(PrimaryArchiveRequired):
            require_public_work(detail)
    with pytest.raises(PixivRestrictedError):
        require_public_work({'restrict':0,'visible':False})


def test_public_source_scope():
    s=SimpleNamespace(id=1,source_type=SyncSourceType.AUTHOR,restrict_mode=SyncRestrict.PUBLIC,remote_user_id='3',account_id=None)
    assert public_sources([s],[1])
    assert not public_sources([s],[1,2])
    s.account_id='1'
    assert not public_sources([s],[1])
    s.account_id=None
    s.source_type=SyncSourceType.BOOKMARKS
    assert not public_sources([s],[1])


@pytest.mark.asyncio
async def test_account_local_keys_share_remote_cooldown(monkeypatch):
    settings=get_settings()
    monkeypatch.setattr(settings,'pixiv_refresh_token','primary')
    monkeypatch.setattr(settings,'pixiv_request_interval_seconds',.02)
    redis=fakeredis.aioredis.FakeRedis(decode_responses=True)
    a=PixivRateLimiter(redis,account_id='2',interval_seconds=.01,cooldown_seconds=1)
    b=PixivRateLimiter(redis,account_id='3',interval_seconds=.01,cooldown_seconds=1)
    main=PixivRateLimiter(redis)
    try:
        assert a.key!=b.key and a.global_key==b.global_key==main.key
        await a.wait()
        assert await redis.exists(a.key+':next',main.key+':next')==2
        await a.penalize('2')
        assert (await b.status())['state']=='cooldown'
        assert (await b.status())['account_cooldown_ms']==0
        await a.pause('challenge')
        assert (await main.status())['state']=='manual_pause'
        await main.resume()
        assert (await b.status())['state']=='cooldown'
    finally:
        await redis.aclose()


def test_dispatcher_keeps_primary_only_jobs_on_primary():
    from app.workers.account_dispatch import AccountDispatcher
    dispatch = AccountDispatcher.__new__(AccountDispatcher)
    dispatch.states = {0:'ready',1:'ready',2:'auth_failed'}
    dispatch.tasks = {}
    dispatch.last = 0
    assert dispatch.available(True) == 1
    assert dispatch.available(False) == 0
    dispatch.tasks[0] = object()
    assert dispatch.available(False) is None
    assert dispatch.available(True) == 1


@pytest.mark.asyncio
async def test_auxiliary_public_guard_precedes_novel_text():
    from unittest.mock import AsyncMock
    from app.clients.pixivpy_client import PixivPyClient
    client = PixivPyClient.__new__(PixivPyClient)
    client.public_only = True
    client.api = SimpleNamespace(novel_detail=object(), novel_text=object())
    client._call = AsyncMock(return_value={'novel':{'restrict':1,'visible':True}})
    with pytest.raises(PrimaryArchiveRequired):
        await client.get_novel_snapshot(42)
    client._call.assert_awaited_once_with(client.api.novel_detail,42)


@pytest.mark.asyncio
async def test_auth_failure_is_account_local_but_429_is_shared(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, 'pixiv_refresh_token', 'primary')
    monkeypatch.setattr(settings, 'pixiv_request_interval_seconds', 2.0)
    monkeypatch.setattr(settings, 'pixiv_global_request_interval_seconds', 2.0)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    from app.core.errors import PixivAuthenticationUnavailableError
    primary = PixivRateLimiter(redis)
    a = PixivRateLimiter(redis, account_id='2', interval_seconds=2, auth_cooldown_seconds=30)
    b = PixivRateLimiter(redis, account_id='3', interval_seconds=2)
    try:
        assert primary.key != primary.global_key == a.global_key == b.global_key
        await a.mark_auth_failure()
        with pytest.raises(PixivAuthenticationUnavailableError):
            await a.check_auth_cooldown()
        await b.check_auth_cooldown()
        await primary.check_auth_cooldown()
        assert (await b.status())['state'] == 'ready'
        await a.penalize('60')
        assert (await b.status())['state'] == 'cooldown'
        assert (await primary.status())['state'] == 'cooldown'
    finally:
        await redis.aclose()


def test_pinned_archive_job_never_rotates_to_another_account():
    from app.workers.account_dispatch import AccountDispatcher
    dispatch = AccountDispatcher.__new__(AccountDispatcher)
    dispatch.states = {0: 'ready', 1: 'auth_cooldown', 2: 'ready'}
    dispatch.tasks = {}
    dispatch.last = 0
    assert dispatch.available(True, 1) is None
    assert dispatch.available(True, 2) == 2
    assert dispatch.available(False, 2) is None


@pytest.mark.asyncio
async def test_worker_auth_probe_respects_account_cooldown():
    from unittest.mock import AsyncMock
    from app.clients.pixivpy_client import PixivPyClient
    from app.core.errors import PixivAuthenticationUnavailableError
    client = PixivPyClient.__new__(PixivPyClient)
    client.rate_limiter = SimpleNamespace(
        check_auth_cooldown=AsyncMock(side_effect=PixivAuthenticationUnavailableError('cooling down')))
    client.get_authenticated_user_id = AsyncMock(return_value=42)
    assert not await client.worker_auth_ready()
    client.get_authenticated_user_id.assert_not_awaited()


def test_disabled_auxiliary_profile_is_not_constructed_or_dispatched(monkeypatch):
    from app.workers import account_dispatch
    settings = SimpleNamespace(pixiv_account_count=2, pixiv_primary_user_id="1",
        pixiv_refresh_token="primary", pixiv_request_interval_seconds=2)
    env = {
        "PIXIV_ACCOUNT_1_USER_ID": "2", "PIXIV_ACCOUNT_1_REFRESH_TOKEN": "one",
        "PIXIV_ACCOUNT_1_ENABLED": "false",
        "PIXIV_ACCOUNT_2_USER_ID": "3", "PIXIV_ACCOUNT_2_REFRESH_TOKEN": "two",
    }
    configured = profiles(settings, env)
    assert [p.enabled for p in configured] == [False, True]
    made = []
    def create(profile, redis):
        made.append(profile.index)
        return object()
    monkeypatch.setattr(account_dispatch, "new_client", create)
    dispatcher = account_dispatch.AccountDispatcher(SimpleNamespace(client=object(), redis=None), configured)
    assert made == [2]
    assert dispatcher.states[1] == "disabled"
    dispatcher.states[2] = "ready"
    dispatcher.last = 0
    assert dispatcher.available(True) == 2
    dispatcher.states[0] = 'ready'
    assert dispatcher.available(False) == 0
    with pytest.raises(ValueError):
        profiles(settings, {**env, "PIXIV_ACCOUNT_1_ENABLED": "typo"})
