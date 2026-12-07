from types import SimpleNamespace
from unittest.mock import AsyncMock
import hashlib

import pytest

from app.workers.pool import profiles, child_environment, heartbeat_key, consumer_name, verify_worker_identity
from app.core.pixiv_rate_limit import PixivRateLimiter
from app.core.config import get_settings


def config(**kw):
    return SimpleNamespace(**{**dict(pixiv_worker_count=2,
        pixiv_worker_pool_expected_user_id="123", pixiv_refresh_token="main-token",
        pixiv_cookie="main-cookie", pixiv_request_interval_seconds=2,
        account_migration_enabled=True, pixiv_pool_worker_index=0), **kw})


def env():
    return {"PIXIV_WORKER_1_REFRESH_TOKEN":"token-one", "PIXIV_WORKER_1_COOKIE":"cookie-one",
        "PIXIV_WORKER_2_REFRESH_TOKEN":"token-two", "PIXIV_WORKER_2_COOKIE":"cookie-two",
        "PIXIV_REFRESH_TOKEN":"main-token", "PIXIV_COOKIE":"main-cookie", "REDIS_URL":"redis://local"}


def test_profiles_isolate_credentials_and_share_primary_digest():
    a,b = profiles(config(), env())
    assert a.primary_digest == b.primary_digest == hashlib.sha256(b"main-token").hexdigest()
    child = child_environment(env(), a)
    assert child["PIXIV_REFRESH_TOKEN"] == "token-one"
    assert child["PIXIV_COOKIE"] == "cookie-one"
    assert child["PIXIV_POOL_WORKER_INDEX"] == "1"
    assert child["SYNC_SCHEDULER_POLL_SECONDS"] == "0"
    assert all("token-two" not in value and "cookie-two" not in value for value in child.values())
    assert "PIXIV_WORKER_1_REFRESH_TOKEN" not in child_environment(env())
    assert "token-one" not in repr(a)
    assert profiles(config(pixiv_worker_count=0), {}) == []


def test_invalid_pool_config_fails_without_secrets():
    for settings, values in [(config(), {}), (config(), {**env(),"PIXIV_WORKER_2_REFRESH_TOKEN":"token-one"}),
                            (config(pixiv_worker_pool_expected_user_id=""),env()),
                            (config(pixiv_request_interval_seconds=0),env())]:
        with pytest.raises(ValueError) as error:
            profiles(settings, values)
        assert "token-one" not in str(error.value)


def test_heartbeat_and_rate_bucket(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings,"pixiv_pool_worker_index",0)
    primary = PixivRateLimiter(credential="main-token")
    monkeypatch.setattr(settings,"pixiv_pool_worker_index",1)
    monkeypatch.setattr(settings,"pixiv_pool_primary_digest",hashlib.sha256(b"main-token").hexdigest())
    child = PixivRateLimiter(credential="other-token")
    assert child.key == primary.key
    assert heartbeat_key("heartbeat",1) == "heartbeat:pool:1"
    assert consumer_name(settings,"host",123) == "pool-1-host-123"


@pytest.mark.asyncio
async def test_identity_checks_primary_and_web_before_claiming():
    client = SimpleNamespace(get_account_identity=AsyncMock(return_value={"app_user_id":"123","web_user_id":"123"}))
    result = SimpleNamespace(scalar_one_or_none=lambda:"123")
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    assert await verify_worker_identity(config(),client,session)
    client.get_account_identity.return_value = {"app_user_id":"456","web_user_id":"456"}
    assert not await verify_worker_identity(config(),client,session)
    client.get_account_identity.return_value = {"app_user_id":"123","web_user_id":"456"}
    assert not await verify_worker_identity(config(),client,session)
    client.get_account_identity.return_value = {"app_user_id":"123","web_user_id":"123"}
    result.scalar_one_or_none = lambda: None
    assert not await verify_worker_identity(config(),client,session)

    assert await verify_worker_identity(config(),client,session,require_active=False)
