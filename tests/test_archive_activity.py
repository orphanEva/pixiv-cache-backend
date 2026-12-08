from datetime import datetime, timezone
import json

import fakeredis.aioredis
import pytest

from app.services.archive_activity import (
    KEY, WINDOW_MS, RETENTION_MS, activity_snapshot, record_archive, record_preview,
)
from app.models.work import WorkType
from app.services.cache_service import CacheService
from test_work_identity import archive


@pytest.mark.asyncio
async def test_rolling_activity_counts_type_bytes_files_and_derivatives():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        await record_archive(redis, history_id=1, kind="novel", version_no=1,
                             assets=[{"file_type": "novel_txt", "size_bytes": 123}])
        await record_archive(redis, history_id=2, kind="manga", version_no=2,
                             assets=[{"file_type": "image", "size_bytes": 10},
                                     {"file_type": "image", "size_bytes": 20}])
        await record_archive(redis, history_id=3, kind="illust", version_no=1,
                             assets=[{"file_type": "image", "size_bytes": 40}])
        await record_archive(redis, history_id=4, kind="ugoira", version_no=1,
                             assets=[{"file_type": "ugoira_zip", "size_bytes": 100},
                                     {"file_type": "ugoira_mp4", "size_bytes": 50}])
        await record_preview(redis, size_bytes=60)
        # Repeated recording of an identical archive commit is deduplicated.
        await record_archive(redis, history_id=1, kind="novel", version_no=1,
                             assets=[{"file_type": "novel_txt", "size_bytes": 123}])
        result = await activity_snapshot(redis)
        recent = result["recent"]
        assert recent["versions"] == 4
        assert recent["new_works"] == 3 and recent["updated_versions"] == 1
        assert recent["files"] == 7 and recent["size_bytes"] == 403
        assert recent["image_files"] == 3 and recent["video_files"] == 2
        assert recent["preview_files"] == 2
        assert all(recent["by_type"][k]["versions"] == 1 for k in ("novel","illust","manga","ugoira"))
        assert len(result["history"]) == 15
        assert result["history"][-1]["versions"] == 4
        assert result["event_count"] == 5
        assert await redis.pttl(KEY) > 0
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_window_excludes_older_events_and_preserves_previous_buckets():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        sec, micro = await redis.time()
        now = sec*1000 + micro//1000
        for i, age in enumerate((1_000, 61_000, RETENTION_MS+1000)):
            await redis.zadd(KEY, {json.dumps({"id": i, "kind": "novel",
                "versions": 1, "size_bytes": 10}): now-age})
        data = await activity_snapshot(redis)
        assert data["recent"]["versions"] == 1
        assert data["history"][-2]["versions"] == 1
        assert sum(row["versions"] for row in data["history"]) == 2
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_cache_counts_only_new_materialized_versions(archive):
    async with archive.sessions() as session:
        service = CacheService(session, archive.client, archive.redis)
        await service.get_novel(801)
        await service.get_novel(801)
        archive.client.revisions["novel"] += 1
        await service.get_novel(801)
        data = await activity_snapshot(archive.redis)
        assert data["recent"]["versions"] == 2
        assert data["recent"]["new_works"] == 1
        assert data["recent"]["updated_versions"] == 1
        assert data["recent"]["by_type"]["novel"]["versions"] == 2


@pytest.mark.asyncio
async def test_telemetry_failure_does_not_fail_archive():
    class BrokenRedis:
        async def eval(self, *args):
            raise ConnectionError("offline")
    await record_archive(BrokenRedis(), history_id=1, kind="novel", version_no=1, assets=[])
