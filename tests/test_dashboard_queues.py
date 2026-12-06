from unittest.mock import AsyncMock

import pytest

from app.api.dashboard import _queue_summary, _sync_job_page, PUBLIC_ASSETS


def test_queue_summary_omits_raw_error_and_cursors():
    job = {"job_id": "abc", "pixiv_id": 9007199254740993, "status": "succeeded",
           "error": "secret", "result": {"complete": False, "pages": 3, "next_params": {"token": "secret"}}}
    assert _queue_summary(job) == {"job_id": "abc", "pixiv_id": "9007199254740993",
                                  "status": "succeeded", "result": {"complete": False, "pages": 3}}
    assert "/api/dashboard/queues/sync" not in PUBLIC_ASSETS
    assert "/api/dashboard/queues/archive" not in PUBLIC_ASSETS


@pytest.mark.asyncio
async def test_sync_page_filters_and_preserves_scan_cursor():
    class Pipe:
        def __init__(self): self.keys = []
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def hgetall(self, key): self.keys.append(key)
        async def execute(self):
            return [{"job_id": k[-32:], "source_id": "2", "attempts": "1",
                     "status": "running", "created_at": "2026-01-01"} for k in self.keys]

    class Redis:
        scan = AsyncMock(side_effect=[(7, ["job:" + "a"*32, "job:other"]), (0, ["job:" + "b"*32])])
        def pipeline(self, transaction=False): return Pipe()

    items, cursor = await _sync_job_page(Redis(), "job:", 0, "running")
    assert cursor == 0
    assert {j["job_id"] for j in items} == {"a"*32, "b"*32}
    assert all(j["source_id"] == 2 for j in items)


@pytest.mark.asyncio
async def test_archive_display_metadata_survives_deduplication():
    import fakeredis.aioredis
    from app.models.work import WorkType
    from app.services.archive_jobs import ArchiveJobQueue
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        queue = ArchiveJobQueue(redis)
        first = await queue.enqueue(WorkType.NOVEL, 123)
        second = await queue.enqueue(WorkType.NOVEL, 123, display_metadata={"title": "小说", "author_name": "作者"})
        assert first["job_id"] == second["job_id"]
        assert second["display_title"] == "小说"
        assert second["display_author_name"] == "作者"
    finally:
        await redis.aclose()
