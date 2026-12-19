import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from fastapi.testclient import TestClient

from app import main
from app.models.work import WorkType, WorkStatus
from app.schemas.library import LibraryStats, LibraryStatsSnapshot
from app.services.library_service import LibraryService
from app.services import library_stats_cache as cache


def stats():
    return LibraryStats(works_total=3, works_by_type={"novel": 3}, works_by_status={"active": 3},
                        authors=1, tags=2, series=1, versions=3, current_files=4,
                        current_storage_bytes=20, archived_files=5,
                        archive_storage_bytes=30, sync_sources=1, source_links=3)


class Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


@pytest.fixture
async def fake(monkeypatch):
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(cache, "get_redis", lambda: r)
    monkeypatch.setattr(cache, "SessionLocal", Session)
    try:
        yield r
    finally:
        await r.aclose()


async def test_cache_miss_no_sql_then_background_refresh(monkeypatch, fake):
    calculate = AsyncMock(return_value=stats())
    monkeypatch.setattr(cache.LibraryService, "stats", calculate)
    c = cache.LibraryStatsCache()
    assert await c.read() is None
    calculate.assert_not_awaited()
    await c.refresh()
    assert (await c.read()).works_total == 3
    assert await fake.ttl(cache.SNAPSHOT_KEY) == -1
    await c.refresh()
    calculate.assert_awaited_once()


async def test_concurrent_and_failed_refresh_preserves_snapshot(monkeypatch, fake):
    old = LibraryStatsSnapshot(**stats().model_dump(),
                               updated_at=datetime.now(timezone.utc)-timedelta(hours=1))
    await fake.set(cache.SNAPSHOT_KEY, old.model_dump_json())
    started, release = asyncio.Event(), asyncio.Event()

    async def fail(self):
        started.set()
        await release.wait()
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cache.LibraryService, "stats", fail)
    c, other = cache.LibraryStatsCache(), cache.LibraryStatsCache()
    job = asyncio.create_task(c.refresh())
    await started.wait()
    await other.refresh()
    release.set()
    await job
    assert (await c.read()).stale
    assert await fake.get(cache.SNAPSHOT_KEY) == old.model_dump_json()
    assert not await fake.exists(cache.LOCK_KEY)
    assert await fake.exists(cache.RETRY_KEY)


async def test_lost_lease_cannot_publish(monkeypatch, fake):
    async def lose(self):
        await fake.set(cache.LOCK_KEY, "new-owner")
        return stats()

    monkeypatch.setattr(cache.LibraryService, "stats", lose)
    await cache.LibraryStatsCache().refresh()
    assert await fake.get(cache.LOCK_KEY) == "new-owner"
    assert not await fake.exists(cache.SNAPSHOT_KEY)


async def test_redis_failure_returns_stale_previous(monkeypatch, fake):
    c = cache.LibraryStatsCache()
    monkeypatch.setattr(cache.LibraryService, "stats", AsyncMock(return_value=stats()))
    await c.refresh()

    async def get_failure(*args):
        raise ConnectionError()

    monkeypatch.setattr(fake, "get", get_failure)
    assert (await c.read()).stale


@pytest.mark.parametrize(("version_rows", "expected_versions"), [
    ([], 0),
    ([("novel", 7)], 7),
    ([("illust", 5), ("novel", 7)], 12),
])
async def test_grouped_statistics_uses_nine_statements(version_rows, expected_versions):
    class Result:
        def all(self):
            return [(WorkType.NOVEL, WorkStatus.ACTIVE, 2),
                    (WorkType.ILLUST, WorkStatus.ACTIVE, 1)]

        def scalar_one(self):
            return 0

        def one(self):
            return (0, 0)

    results = [Result() for _ in range(9)]
    results[4] = SimpleNamespace(all=lambda: version_rows)
    session = SimpleNamespace(execute=AsyncMock(side_effect=results))
    result = await LibraryService(session).stats()
    assert result.works_total == 3
    assert result.works_by_type["novel"] == 2
    assert result.works_by_status["active"] == 3
    assert result.versions == expected_versions
    assert session.execute.await_count == 9
    assert "GROUP BY" in str(session.execute.call_args_list[0].args[0])
    from sqlalchemy.dialects import mysql
    history_sql = str(session.execute.call_args_list[4].args[0].compile(dialect=mysql.dialect()))
    assert "FROM work_history" in history_sql
    assert "GROUP BY work_history.work_kind" in history_sql


def test_auth_check_respects_middleware(monkeypatch):
    monkeypatch.setattr(main.settings, "api_key", "x"*32)
    client = TestClient(main.app)
    assert client.get("/api/auth/check").status_code == 401
    assert client.get("/api/auth/check", headers={"X-API-Key": "x"*32}).json() == {"authenticated": True}
    monkeypatch.setattr(main.settings, "api_key", "")
    assert client.get("/api/auth/check").status_code == 503


def test_snapshot_routes_are_nonblocking(monkeypatch):
    from app.api import library
    monkeypatch.setattr(main.settings, "api_key", "x"*32)
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(library.library_stats_cache, "read", read)
    from unittest.mock import Mock
    refresh = Mock()
    monkeypatch.setattr(library.library_stats_cache, "request_refresh", refresh)
    client = TestClient(main.app)
    headers = {"X-API-Key": "x"*32}
    assert client.get("/api/library/stats").status_code == 401
    assert client.get("/api/library/stats", headers=headers).status_code == 503
    assert client.post("/api/library/stats/refresh", headers=headers).status_code == 202
    assert refresh.call_count == 2
    read.return_value = LibraryStatsSnapshot(**stats().model_dump(), updated_at=datetime.now(timezone.utc))
    response = client.get("/api/library/stats", headers=headers)
    assert response.status_code == 200
    assert response.json()["works_total"] == 3
    assert response.json()["updated_at"]
