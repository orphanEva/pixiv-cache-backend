from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from app.core.config import get_settings
from app.core.errors import PixivAuthError, PixivNotFoundError, PixivRestrictedError
from app.models.work import PixivWork, ResourceStatus, SyncSource, SyncSourceType
from app.schemas.pixiv import DiscoveryPage, DiscoveredWork
from app.models.work import WorkType
from app.services.cache_service import CacheService
from app.services.resource_status import ResourceLedger, ResourceCooldown
from app.services.source_sync import SourceSyncService
from test_work_identity import archive


@pytest.mark.asyncio
async def test_missing_observations_escalate_only_after_spaced_checks(archive):
    now = datetime(2026, 1, 1)
    async with archive.sessions() as session:
        ledger = ResourceLedger(session)
        async def fail(at):
            row = await ledger.failure("novel", 701, "primary:42", PixivNotFoundError("missing"),
                                       observed_at=at, metadata={"title": "known title", "source_ids": [7]})
            await session.commit()
            return row
        row = await fail(now)
        assert row.status == "suspected_missing" and row.missing_count == 1
        assert row.next_check_at == now + timedelta(days=1)
        row = await fail(now + timedelta(minutes=1))
        assert row.missing_count == 1 and row.next_check_at == now + timedelta(days=1)
        row = await fail(now + timedelta(days=1))
        assert row.missing_count == 2 and row.next_check_at == now + timedelta(days=8)
        row = await fail(now + timedelta(days=8))
        assert row.status == "long_unavailable" and row.next_check_at == now + timedelta(days=38)
        assert row.title == "known title" and row.source_ids == [7]
        other = await ledger.failure("novel", 701, "auxiliary:99", PixivRestrictedError("denied"), observed_at=now)
        assert other.status == "restricted" and other.missing_count == 0
        assert await ledger.failure("novel", 701, "primary:42", PixivAuthError("auth")) is None
        await session.commit()
        assert await ledger.recovered("novel", 701, "primary:42", archived=True)
        await session.commit()
        assert (await ledger.get("novel", 701, "primary:42")).status == "recovered"
        assert (await ledger.get("novel", 701, "auxiliary:99")).status == "restricted"


@pytest.mark.asyncio
async def test_unarchived_work_retains_evidence_and_skips_duplicate_probe(archive, monkeypatch):
    monkeypatch.setattr(get_settings(), "resource_status_enabled", True)
    archive.client.expected_user_id = "42"
    original = archive.client.get_novel_snapshot
    failed = AsyncMock(side_effect=PixivNotFoundError("missing"))
    monkeypatch.setattr(archive.client, "get_novel_snapshot", failed)
    async with archive.sessions() as session:
        service = CacheService(session, archive.client, archive.redis)
        service.resource_job = {"priority": "normal", "display_title": "Lost chapter", "source_ids": [8]}
        with pytest.raises(PixivNotFoundError):
            await service.get_novel(760)
        assert await session.get(PixivWork, ("novel", "760")) is None
        row = await ResourceLedger(session).get("novel", 760, "primary:42")
        assert row.title == "Lost chapter" and row.source_ids == [8] and not row.archived
        with pytest.raises(ResourceCooldown):
            await service.get_novel(760)
        assert failed.await_count == 1
        monkeypatch.setattr(archive.client, "get_novel_snapshot", original)
        service.resource_job = {"priority": "manual"}
        await service.get_novel(760)
        await session.refresh(row)
        assert row.status == "recovered" and row.archived


@pytest.mark.asyncio
async def test_author_source_backoff_preserves_subscription(archive, monkeypatch):
    monkeypatch.setattr(get_settings(), "resource_status_enabled", True)
    monkeypatch.setattr(get_settings(), "author_graph_enabled", False)
    archive.client.expected_user_id = "42"
    fetch = AsyncMock(side_effect=PixivNotFoundError("missing"))
    archive.client.discover_author_novels = fetch
    async with archive.sessions() as session:
        source = SyncSource(id=123, source_type=SyncSourceType.AUTHOR, remote_user_id="321",
                            include_illust=False, include_novel=True, enabled=True)
        session.add(source)
        await session.commit()
        service = SourceSyncService(session, archive.client, archive.redis)
        with pytest.raises(PixivNotFoundError):
            await service.run_source(source)
        await session.refresh(source)
        row = await ResourceLedger(session).get("author", 321, "primary:42")
        assert source.enabled and source.next_run_at == row.next_check_at
        assert (await service.run_source(source))["reason"] == "resource_cooldown"
        assert fetch.await_count == 1
        fetch.side_effect = None
        fetch.return_value = DiscoveryPage(items=[DiscoveredWork(pixiv_id=761, work_type=WorkType.NOVEL)])
        result = await service.run_source(source, full=True)
        assert result["complete"]
        await session.refresh(row)
        assert row.status == "recovered"


@pytest.mark.asyncio
async def test_manual_check_cannot_accelerate_missing_count(archive):
    async with archive.sessions() as session:
        ledger = ResourceLedger(session)
        now = datetime(2026, 1, 1)
        row = await ledger.failure("novel", 850, "primary:42", PixivNotFoundError("missing"), observed_at=now)
        row.next_check_at = now + timedelta(minutes=1)
        await session.commit()
        row = await ledger.failure("novel", 850, "primary:42", PixivNotFoundError("missing"),
                                   observed_at=now + timedelta(minutes=1))
        await session.commit()
        assert row.missing_count == 1
        assert row.next_check_at == now + timedelta(days=1)
