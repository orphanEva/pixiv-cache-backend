"""Redis-backed request pacing shared by API, archive and sync processes."""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from app.core.config import get_settings
from app.core.errors import (PixivUnavailableError, PixivAuthenticationUnavailableError,
                             PixivRemotePausedError, PixivRequestGateUnavailableError)


def rate_limit_payload(payload) -> bool:
    """Recognize explicit API error fields, never arbitrary response/page text."""
    if not isinstance(payload, dict) or not payload.get('error'):
        return False
    error = payload['error']
    fields = [error] if isinstance(error, str) else []
    if isinstance(error, dict):
        for name in ('status_code', 'http_status', 'status', 'code'):
            if str(error.get(name)) == '429':
                return True
        fields.extend(error.get(name) for name in ('code', 'message', 'user_message', 'reason', 'details'))
    elif error is True:
        fields.extend(payload.get(name) for name in ('code', 'message', 'reason'))
    return any(
        isinstance(value, str) and bool(re.search(
            r'\brate[\s_-]*limit(?:ed|ing)?\b|\btoo many requests\b', value, re.IGNORECASE
        ))
        for value in fields
    )


def response_is_challenge(response) -> bool:
    return str((getattr(response, "headers", None) or {}).get("cf-mitigated", "")).strip().lower() == "challenge"


def response_is_rate_limit(response) -> bool:
    """Some Pixiv endpoints report rate_limit inside HTTP 400/403 or 200."""
    if response.status_code == 429:
        return True
    try:
        return rate_limit_payload(response.json())
    except (TypeError, ValueError):
        return False


# Redis TIME avoids clock skew between containers. A request only claims the
# current slot, rather than reserving future slots that could bypass a new 429.
_ACQUIRE = """
if redis.call('EXISTS', KEYS[3]) == 1 or redis.call('EXISTS', KEYS[6]) == 1 then return -1 end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ready = 0
for _, i in ipairs({1,2,4,5}) do
    if i ~= 4 or tonumber(ARGV[2]) > 0 then
        ready = math.max(ready, tonumber(redis.call('GET', KEYS[i]) or '0'))
    end
end
if ready > now then return ready - now end
redis.call('SET', KEYS[1], now + tonumber(ARGV[1]), 'PX', math.max(1000, tonumber(ARGV[1]) * 2))
if tonumber(ARGV[2]) > 0 then
    redis.call('SET', KEYS[4], now + tonumber(ARGV[2]), 'PX', math.max(1000, tonumber(ARGV[2]) * 2))
end
return 0
"""

_COOLDOWN = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local until_at = now + tonumber(ARGV[1])
for _, key in ipairs(KEYS) do
    until_at = math.max(until_at, tonumber(redis.call('GET', key) or '0'))
end
for _, key in ipairs(KEYS) do
    redis.call('SET', key, until_at, 'PX', math.max(1000, until_at - now))
end
return until_at - now
"""


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse both RFC Retry-After forms without accepting NaN/infinity."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            target = parsedate_to_datetime(str(value))
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            seconds = (target - (now or datetime.now(timezone.utc))).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


class PixivRateLimiter:
    def __init__(self, redis_client=None, *, credential: str | None = None,
                 interval_seconds: float | None = None,
                 cooldown_seconds: float | None = None, account_id: str | None = None,
                 auth_cooldown_seconds: float | None = None, settings=None, shared_identity=None) -> None:
        settings = settings if settings is not None else get_settings()
        self.redis = redis_client
        self.interval = max(0.0, float(interval_seconds if interval_seconds is not None
                                       else getattr(settings, 'pixiv_request_interval_seconds', 2.0)))
        self.cooldown = max(0.0, float(cooldown_seconds if cooldown_seconds is not None
                                       else getattr(settings, 'pixiv_rate_limit_cooldown_seconds', 300.0)))
        self.auth_cooldown = float(auth_cooldown_seconds if auth_cooldown_seconds is not None
                                   else getattr(settings, 'pixiv_auth_failure_cooldown_seconds', 300))
        identity = (credential or settings.pixiv_refresh_token or settings.pixiv_cookie or 'anonymous').strip()
        digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
        prefix = getattr(settings, 'pixiv_rate_limit_prefix', 'pixiv:rate')
        # Hash tag also keeps the two keys in one Redis Cluster slot.
        self.key = f'{prefix}:{{{digest}}}'
        self.global_key = self.key
        self.global_interval = self.interval
        primary = (settings.pixiv_refresh_token or settings.pixiv_cookie or 'anonymous').strip()
        configured_global = getattr(settings, 'pixiv_global_request_interval_seconds', None)
        if account_id is None and shared_identity is not None:
            # Stable V10 primary identity shares cooldown with helpers, while
            # its own next-request key stays independent of the global pace.
            self.global_key=f'{prefix}:{{{hashlib.sha256(shared_identity.encode("utf-8")).hexdigest()}}}'
            self.key=self.global_key+':primary'
            self.global_interval=float(configured_global if configured_global is not None else self.interval)
        elif account_id is None and identity == primary and interval_seconds is None and configured_global is not None:
            # Keep the legacy aggregate Redis bucket so existing upstream pauses survive.
            self.global_interval = float(configured_global)
            self.key = self.global_key + ':primary'
        if account_id is not None:
            if not re.fullmatch(r'[1-9][0-9]*', account_id):
                raise ValueError('Invalid account ID')
            # Same Redis hash slot as the original primary request bucket.
            primary = (shared_identity or settings.pixiv_refresh_token or settings.pixiv_cookie or 'anonymous').strip()
            primary_digest = hashlib.sha256(primary.encode('utf-8')).hexdigest()
            self.global_key = f'{prefix}:{{{primary_digest}}}'
            self.key = self.global_key + ':account:' + account_id
            self.global_interval = float(configured_global if configured_global is not None else settings.pixiv_request_interval_seconds)
            if self.global_interval < 0 or self.interval <= 0:
                raise ValueError('Account pool requires positive pacing')

    def _redis(self):
        if self.redis is None:
            raise PixivUnavailableError('Explicit V10 Redis limiter dependency required')
        return self.redis

    async def wait(self) -> None:
        # Explicitly setting zero disables pacing (useful for offline tests).
        if self.interval <= 0:
            return
        while True:
            try:
                delay_ms = int(await self._redis().eval(
                    _ACQUIRE, 6, self.key + ':next', self.key + ':cooldown', self.key + ':manual_pause',
                    self.global_key + ':next', self.global_key + ':cooldown', self.global_key + ':manual_pause',
                    max(1, math.ceil(self.interval * 1000)), max(0, math.ceil(self.global_interval * 1000)),
                ))
            except Exception:
                # Do not silently send an unthrottled burst when Redis is down.
                raise PixivRequestGateUnavailableError('Pixiv request limiter is unavailable') from None
            if delay_ms < 0:
                raise PixivRemotePausedError('Pixiv remote requests manually paused; operator review required')
            if delay_ms == 0:
                return
            await asyncio.sleep(min(delay_ms / 1000, 1.0))

    def auth_key(self) -> str:
        # Authentication failure is isolated from shared upstream cooldown.
        # Use the legacy primary bucket for the primary auth gate even when
        # explicit aggregate pacing splits its request bucket.
        return (self.global_key if self.key == self.global_key + ':primary' else self.key) + ':auth_failure'

    async def auth_retry_after(self) -> float:
        if self.interval <= 0:
            return 0.0  # existing offline-test mode
        try:
            return max(0, int(await self._redis().pttl(self.auth_key()))) / 1000
        except Exception:
            raise PixivUnavailableError('Pixiv authentication gate unavailable') from None

    async def check_auth_cooldown(self) -> None:
        if await self.auth_retry_after() > 0:
            raise PixivAuthenticationUnavailableError('Pixiv account authentication cooling down')

    async def mark_auth_failure(self) -> None:
        if self.interval <= 0:
            return
        try:
            await self._redis().eval(_COOLDOWN, 1, self.auth_key(),
                                     max(1, math.ceil(self.auth_cooldown * 1000)))
        except Exception:
            raise PixivUnavailableError('Pixiv authentication gate unavailable') from None

    async def penalize(self, retry_after: str | None = None) -> None:
        if self.interval <= 0:
            return
        delay = max(self.cooldown, retry_after_seconds(retry_after) or 0.0)
        try:
            await self._redis().eval(_COOLDOWN, 2, self.key + ':cooldown', self.global_key + ':cooldown',
                                     max(1, math.ceil(delay * 1000)))
        except Exception:
            raise PixivUnavailableError('Pixiv request limiter is unavailable') from None

    async def pause(self, reason="operator_pause") -> None:
        if reason not in {"operator_pause", "challenge"}:
            raise ValueError("Unknown pause reason")
        try:
            await self._redis().set(self.global_key + ':manual_pause', reason)
        except Exception:
            raise PixivUnavailableError('Pixiv request limiter is unavailable') from None

    async def resume(self) -> None:
        # A manual resume never clears a server-directed cooldown.
        try:
            await self._redis().delete(self.global_key + ':manual_pause')
        except Exception:
            raise PixivUnavailableError('Pixiv request limiter is unavailable') from None

    async def acknowledge_pause(self, expected_reason: str) -> bool:
        # Operator-reviewed removal of this local marker only. Never clear
        # cooldowns or make an upstream request, and reject a changed reason.
        if expected_reason not in {'challenge', 'operator_pause'}:
            raise ValueError('Unknown pause reason')
        script = """
        if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
        return redis.call('DEL', KEYS[1])
        """
        try:
            return bool(await self._redis().eval(script, 1, self.global_key + ':manual_pause', expected_reason))
        except Exception:
            raise PixivRequestGateUnavailableError('Pixiv request limiter is unavailable') from None

    async def status(self) -> dict:
        try:
            async with self._redis().pipeline(transaction=True) as pipe:
                pipe.get(self.global_key + ':manual_pause')
                pipe.pttl(self.global_key + ':cooldown')
                pipe.pttl(self.key + ':cooldown')
                pause, global_ttl, local_ttl = await pipe.execute()
            if isinstance(pause,bytes):pause=pause.decode()
            return {"state": "manual_pause" if pause else "cooldown" if max(global_ttl, local_ttl) > 0 else "ready",
                    "reason": pause if pause in {"challenge", "operator_pause"} else None,
                    "cooldown_ms": max(0, global_ttl, local_ttl),
                    "account_cooldown_ms": max(0, local_ttl),
                    "shared_cooldown_ms": max(0, global_ttl)}
        except Exception:
            raise PixivUnavailableError('Pixiv request limiter is unavailable') from None

    async def wait_for_consumer(self, stop_event: asyncio.Event) -> bool:
        if self.interval <= 0:  # offline tests only
            return not stop_event.is_set()
        while not stop_event.is_set():
            if (await self.status())["state"] == "ready":
                return True
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
        return False
