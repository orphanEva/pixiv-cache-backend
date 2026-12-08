"""Explicit credential profiles; one auxiliary SDK client per account in archive process."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

from app.core.errors import PrimaryArchiveRequired, PixivRestrictedError
from app.core.pixiv_rate_limit import PixivRateLimiter


@dataclass(frozen=True)
class AccountProfile:
    index: int
    user_id: str
    refresh_token: str = field(repr=False)
    cookie: str = field(repr=False)
    interval: float
    auth_cooldown: float = 300.0
    enabled: bool = True


def profiles(settings, env: Mapping[str, str]) -> list[AccountProfile]:
    if not settings.pixiv_account_count:
        return []
    main_id = settings.pixiv_primary_user_id.strip()
    if not re.fullmatch(r'[1-9][0-9]*', main_id) or not settings.pixiv_refresh_token.strip():
        raise ValueError('Configure primary account ID and refresh token before enabling account pool')
    if settings.pixiv_request_interval_seconds <= 0:
        raise ValueError('Account pool requires positive shared request pacing')
    ids, tokens = {main_id}, {settings.pixiv_refresh_token.strip()}
    out = []
    for i in range(1, settings.pixiv_account_count + 1):
        stem = f'PIXIV_ACCOUNT_{i}_'
        uid = env.get(stem+'USER_ID','').strip()
        token = env.get(stem+'REFRESH_TOKEN','').strip()
        cookie = env.get(stem+'COOKIE','').strip()
        enabled_value = str(env.get(stem+'ENABLED','true')).strip().lower()
        if enabled_value not in {'true', 'false', '1', '0', 'yes', 'no'}:
            raise ValueError(f'Invalid account {i} enabled flag')
        enabled = enabled_value in {'true', '1', 'yes'}
        try:
            interval = float(env.get(stem+'REQUEST_INTERVAL_SECONDS', settings.pixiv_request_interval_seconds))
            auth_cooldown = float(env.get(stem+'AUTH_FAILURE_COOLDOWN_SECONDS', getattr(settings, 'pixiv_auth_failure_cooldown_seconds', 300)))
        except ValueError:
            raise ValueError(f'Invalid account {i} interval') from None
        import math
        if (not re.fullmatch(r'[1-9][0-9]*',uid) or uid in ids or not token or token in tokens
                or not math.isfinite(interval) or interval <= 0
                or not math.isfinite(auth_cooldown) or auth_cooldown < 1):
            raise ValueError(f'Invalid or duplicate account {i} configuration')
        if '\n' in cookie or '\r' in cookie:
            raise ValueError(f'Invalid account {i} cookie')
        ids.add(uid)
        tokens.add(token)
        out.append(AccountProfile(i,uid,token,cookie,interval,auth_cooldown,enabled))
    return out


def require_public_work(detail) -> None:
    if isinstance(detail, dict) and detail.get('visible') is False:
        raise PixivRestrictedError('Auxiliary account cannot access this work')
    # No inference from account-relative visibility alone. Missing fields fail closed.
    if not isinstance(detail, dict) or type(detail.get('restrict')) is not int or detail['restrict'] != 0 or detail.get('visible') is not True:
        raise PrimaryArchiveRequired('Work is not explicitly confirmed public')


def new_client(profile, redis):
    from app.clients.pixivpy_client import PixivPyClient
    return PixivPyClient(
        refresh_token=profile.refresh_token, cookie=profile.cookie,
        expected_user_id=profile.user_id, public_only=True,
        rate_limiter=PixivRateLimiter(redis, account_id=profile.user_id, interval_seconds=profile.interval,
                                     auth_cooldown_seconds=profile.auth_cooldown),
    )
