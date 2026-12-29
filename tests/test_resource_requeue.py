from datetime import datetime

import pytest

from app.core.config import get_settings
from app.core.errors import PixivNotFoundError
from app.models.work import SyncSource, SyncSourceType, WorkType
from app.services.archive_jobs import ArchiveJobQueue
from app.services.resource_requeue import requeue_page
from app.services.resource_status import ResourceLedger
from test_work_identity import archive


@pytest.mark.asyncio
async def test_all_scopes_deduplicate_and_page_in_normal_queue(archive, monkeypatch):
    monkeypatch.setattr(get_settings(), "resource_status_enabled", True)
    async with archive.sessions() as session:
        ledger = ResourceLedger(session)
        for rid, scope in [(501, "primary:42"), (501, "auxiliary:99"), (502, "auxiliary:99")]:
            await ledger.failure("illust", rid, scope, PixivNotFoundError("missing"),
                                 observed_at=datetime(2026, 1, 1))
        await session.commit()
        preview = await requeue_page(session, archive.redis, dry_run=True, limit=1)
        assert preview["counts"] == {"observations": 2, "resources": 1, "would_queue": 1}
        queue = ArchiveJobQueue(archive.redis)
        assert await archive.redis.xlen(queue.stream) == 0
        one = await requeue_page(session, archive.redis, limit=1)
        two = await requeue_page(session, archive.redis, cursor=one["next_cursor"], limit=1)
        assert one["counts"]["queued"] == two["counts"]["queued"] == 1
        assert two["next_cursor"] is None
        assert await archive.redis.xlen(queue.stream) == 2
        assert await archive.redis.xlen(queue.priority_stream) == 0
        repeat = await requeue_page(session, archive.redis)
        assert repeat["counts"]["merged"] == 2
        assert (await ledger.get("illust", 501, "auxiliary:99")).status == "suspected_missing"
        assert (await ledger.get("illust", 501, "primary:42")).status == "suspected_missing"


@pytest.mark.asyncio
async def test_explicit_auxiliary_only_public_sources_and_conflicts(archive, monkeypatch):
    monkeypatch.setattr(get_settings(), "resource_status_enabled", True)
    async with archive.sessions() as session:
        session.add(SyncSource(id=52, source_type=SyncSourceType.AUTHOR, remote_user_id="321"))
        await session.commit()
        ledger = ResourceLedger(session)
        await ledger.failure("novel", 601, "auxiliary:99", PixivNotFoundError("missing"),
                             metadata={"source_ids": [52]})
        await ledger.failure("novel", 602, "primary:42", PixivNotFoundError("missing"))
        await session.commit()
        result = await requeue_page(session, archive.redis, account=(1, "99"))
        assert result["counts"]["queued"] == 1
        assert result["counts"]["skipped_account_ineligible"] == 1
        queue = ArchiveJobQueue(archive.redis)
        jobs = (await queue.list_jobs(status="queued", page=1, page_size=20))["items"]
        assert jobs[0]["required_account"] == "1"
        assert jobs[0]["required_user_id"] == "99"
        assert jobs[0]["resource_recheck"] == "1"
        again = await requeue_page(session, archive.redis, account=(1, "99"))
        assert again["counts"]["merged"] == 1
        conflict = await queue.enqueue(WorkType.NOVEL, 601, recheck=True, recheck_account=(2, "100"))
        assert conflict["route_conflict"]
        assert await archive.redis.xlen(queue.stream) == 1
