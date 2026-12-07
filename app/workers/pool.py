"""Opt-in worker pool: same verified Pixiv account, isolated SDK sessions.

Do not claim a stream entry until the configured account and active account
agree. All workers retain the existing primary credential rate-limit bucket.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Mapping

from sqlalchemy import select

from app.models.work import AccountMigrationState


@dataclass(frozen=True)
class WorkerProfile:
    index: int
    refresh_token: str = field(repr=False)
    cookie: str = field(repr=False)
    primary_digest: str = field(repr=False)


def profiles(settings, environ: Mapping[str, str]) -> list[WorkerProfile]:
    count = settings.pixiv_worker_count
    if not count:
        return []
    expected = settings.pixiv_worker_pool_expected_user_id.strip()
    if not re.fullmatch(r"[1-9][0-9]*", expected):
        raise ValueError("Set PIXIV_WORKER_POOL_EXPECTED_USER_ID to the primary Pixiv user ID")
    primary = settings.pixiv_refresh_token.strip()
    if not primary:
        raise ValueError("Primary PIXIV_REFRESH_TOKEN is required for the pool")
    if settings.pixiv_request_interval_seconds <= 0:
        raise ValueError("Worker pool requires a positive shared Pixiv request interval")
    digest = hashlib.sha256(primary.encode()).hexdigest()
    seen = {primary}
    result = []
    for index in range(1, count + 1):
        token = environ.get(f"PIXIV_WORKER_{index}_REFRESH_TOKEN", "").strip()
        cookie = environ.get(f"PIXIV_WORKER_{index}_COOKIE", "").strip()
        if not token or token in seen:
            raise ValueError(f"Worker {index} requires its own distinct refresh token")
        if settings.pixiv_cookie and not cookie:
            raise ValueError(f"Worker {index} requires a Web cookie for the same account")
        seen.add(token)
        result.append(WorkerProfile(index, token, cookie, digest))
    return result


def child_environment(env: Mapping[str, str], profile: WorkerProfile | None = None) -> dict[str, str]:
    # Do not pass other workers' credentials or internal overrides to children.
    result = {key: value for key, value in env.items()
              if not re.fullmatch(r"PIXIV_WORKER_\d+_(REFRESH_TOKEN|COOKIE|ACCESS_TOKEN)", key)
              and key not in {"PIXIV_POOL_WORKER_INDEX", "PIXIV_POOL_PRIMARY_DIGEST"}}
    if profile:
        result.update(PIXIV_REFRESH_TOKEN=profile.refresh_token, PIXIV_COOKIE=profile.cookie,
                      PIXIV_POOL_WORKER_INDEX=str(profile.index),
                      PIXIV_POOL_PRIMARY_DIGEST=profile.primary_digest,
                      # Scheduling and global account migration belong to primary only.
                      # Keep account_migration_enabled itself intact for source identity guards.
                      SYNC_SCHEDULER_POLL_SECONDS="0", REMOTE_RECHECK_ENABLED="false")
    return result


def consumer_name(settings, hostname: str, pid: int) -> str:
    index = getattr(settings, "pixiv_pool_worker_index", 0)
    return f"pool-{index}-{hostname}-{pid}" if index else f"{hostname}-{pid}"


def heartbeat_key(base: str, index: int) -> str:
    return f"{base}:pool:{index}" if index else base


async def verify_worker_identity(settings, client, session, *, require_active=True) -> bool:
    expected = settings.pixiv_worker_pool_expected_user_id.strip()
    if not expected:
        return False
    identity = await client.get_account_identity(force=False)
    if str(identity.get("app_user_id")) != expected:
        return False
    web_id = identity.get("web_user_id")
    if settings.pixiv_cookie and str(web_id) != expected:
        return False
    if require_active and settings.account_migration_enabled:
        active = (await session.execute(select(AccountMigrationState.active_user_id)
                         .where(AccountMigrationState.id == 1))).scalar_one_or_none()
        if str(active) != expected:
            return False
    return True
