from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from app.models.work import WorkType
from app.services.archive_jobs import ArchiveJobQueue


@pytest.fixture
async def queue():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield ArchiveJobQueue(redis)
    finally:
        await redis.aclose()


@pytest.mark.asyncio
async def test_concurrent_enqueue_publishes_one_job_with_all_sources(queue):
    jobs = await asyncio.gather(*(
        queue.enqueue(WorkType.NOVEL, 123, source_id=index)
        for index in range(1, 21)
    ))
    assert len({job["job_id"] for job in jobs}) == 1
    assert await queue.redis.xlen(queue.stream) == 1
    stored = await queue.get(jobs[0]["job_id"])
    assert stored["source_ids"] == list(range(1, 21))
    assert stored["bookmark_if_missing"] is False


@pytest.mark.asyncio
async def test_bookmark_upgrade_only_merges_before_processing(queue):
    automatic = await queue.enqueue(WorkType.NOVEL, 1, force_refresh=False)
    manual = await queue.enqueue(
        WorkType.NOVEL, 1, bookmark_if_missing=True, force_refresh=False,
    )
    assert manual["job_id"] == automatic["job_id"]
    assert manual["bookmark_if_missing"] is True
    await queue.mark_running(manual["job_id"], "worker")
    merged = await queue.enqueue(WorkType.NOVEL, 1, force_refresh=False, source_id=9)
    assert merged["job_id"] == manual["job_id"]
    assert merged["bookmark_if_missing"] is True

    running = await queue.enqueue(WorkType.NOVEL, 2, force_refresh=False)
    await queue.mark_running(running["job_id"], "worker")
    later = await queue.enqueue(
        WorkType.NOVEL, 2, force_refresh=False, bookmark_if_missing=True,
    )
    assert later["job_id"] != running["job_id"]
    assert (await queue.get(running["job_id"]))["bookmark_if_missing"] is False


@pytest.mark.asyncio
async def test_finalizing_is_recoverable_and_does_not_accept_new_sources(queue):
    old = await queue.enqueue(WorkType.NOVEL, 3, source_id=1, bookmark_if_missing=True)
    await queue.mark_running(old["job_id"], "crashed-worker")
    await queue.mark_finalizing(old["job_id"])
    newer = await queue.enqueue(WorkType.NOVEL, 3, source_id=2)
    assert newer["job_id"] != old["job_id"]
    recovered = await queue.mark_running(old["job_id"], "replacement-worker")
    assert recovered["status"] == "running"
    assert recovered["attempts"] == 2
    assert recovered["bookmark_if_missing"] is True
    assert recovered["source_ids"] == [1]
    await queue.mark_succeeded(old["job_id"], {"saved": True})
    assert await queue.redis.get(queue.dedupe_key(WorkType.NOVEL, 3)) == newer["job_id"]


@pytest.mark.asyncio
async def test_replay_preserves_bookmark_requirement(queue):
    job = await queue.enqueue(WorkType.NOVEL, 4, bookmark_if_missing=True)
    await queue.mark_failed(job["job_id"], ValueError("fixture"))
    replayed = await queue.replay(job["job_id"])
    assert replayed["job_id"] != job["job_id"]
    assert replayed["bookmark_if_missing"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ValueError("bad input"), asyncio.CancelledError()])
async def test_worker_leaves_pending_message_when_cancelled_or_status_write_fails(monkeypatch, failure, maintenance_redis):
    from app.workers import archive_worker as module

    job = {"job_id": "job", "pixiv_id": 8, "kind": "novel", "attempts": 1,
           "force_refresh": False, "bookmark_if_missing": True}
    queue = SimpleNamespace(
        mark_running=AsyncMock(return_value=job), ack=AsyncMock(),
        mark_dead=AsyncMock(side_effect=ConnectionError("Redis unavailable")),
    )
    worker = object.__new__(module.ArchiveWorker)
    worker.queue = queue
    worker.consumer = "test"
    worker.client = object()
    worker.redis = maintenance_redis
    worker.settings = SimpleNamespace(archive_job_max_attempts=5)
    worker._touch_job_lease = AsyncMock()

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    service = SimpleNamespace(_get=AsyncMock(side_effect=failure))
    monkeypatch.setattr(module, "SessionLocal", Session)
    monkeypatch.setattr(module, "CacheService", lambda *args, **kwargs: service)
    expected = asyncio.CancelledError if isinstance(failure, asyncio.CancelledError) else ConnectionError
    with pytest.raises(expected):
        await worker._process("1-0", "job")
    queue.ack.assert_not_awaited()
    assert service._get.await_args.kwargs["bookmark_if_missing"] is True


@pytest.mark.asyncio
async def test_active_archive_job_and_dedupe_do_not_expire(queue):
    job = await queue.enqueue(WorkType.NOVEL, 882233)
    assert await queue.redis.ttl(queue.status_key(job["job_id"])) == -1
    assert await queue.redis.ttl(queue.dedupe_key(WorkType.NOVEL, 882233)) == -1
    await queue.mark_succeeded(job["job_id"], {})
    assert await queue.redis.ttl(queue.status_key(job["job_id"])) > 0
    assert await queue.redis.exists(queue.dedupe_key(WorkType.NOVEL, 882233)) == 0


@pytest.mark.asyncio
async def test_backpressure_hysteresis(queue, monkeypatch):
    monkeypatch.setattr(queue.settings, "archive_queue_high_watermark", 3)
    monkeypatch.setattr(queue.settings, "archive_queue_low_watermark", 1)
    for i in range(3):
        await queue.enqueue(WorkType.NOVEL, 99100+i)
    assert (await queue.backpressure())["paused"]
    for i in range(2):
        message, job_id = await queue.read_one("pressure-test", block_ms=1)
        await queue.mark_succeeded(job_id, {})
        await queue.ack(message)
        assert (await queue.backpressure())["paused"] is (i == 0)


@pytest.mark.asyncio
async def test_priority_lane_and_normal_fairness(queue):
    normal = await queue.enqueue(WorkType.NOVEL, 994001)
    urgent = [await queue.enqueue(WorkType.NOVEL, 994010+i, priority="manual") for i in range(4)]
    for expected in urgent[:3] + [normal, urgent[3]]:
        message, job_id = await queue.read_one("priority-test", block_ms=1)
        assert job_id == expected["job_id"]
        assert message.startswith("priority/") == (expected["priority"] == "manual")
        await queue.mark_succeeded(job_id, {})
        await queue.ack(message)
    assert await queue.redis.xlen(queue.stream) == 0
    assert await queue.redis.xlen(queue.priority_stream) == 0


@pytest.mark.asyncio
async def test_local_dead_recovery_excludes_remote_errors(queue):
    from sqlalchemy.exc import IntegrityError
    from app.core.errors import PixivRestrictedError
    first = await queue.enqueue(WorkType.NOVEL, 993201)
    second = await queue.enqueue(WorkType.NOVEL, 993202)
    await queue.mark_dead(first["job_id"], IntegrityError("INSERT", {},
        Exception(1062, "Duplicate entry 'test' for key 'tags.uk_tag_name'")), reason="non_retryable")
    await queue.mark_dead(second["job_id"], PixivRestrictedError("denied"), reason="non_retryable")
    preview = await queue.recover_local_failures(dry_run=True, limit=100)
    assert {j["job_id"] for j in preview["jobs"]} == {first["job_id"]}
    result = await queue.recover_local_failures(dry_run=False, limit=100)
    assert result["replayed"] == 1
    assert (await queue.get(first["job_id"]))["recovered_to"] == result["job_ids"][0]
    assert not (await queue.recover_local_failures(dry_run=True, limit=100))["jobs"]


@pytest.mark.asyncio
async def test_batched_legacy_protection_preserves_active_and_terminal_ttl(queue):
    active = await queue.enqueue(WorkType.ILLUST, 881, source_id=9)
    terminal = await queue.enqueue(WorkType.NOVEL, 882)
    await queue.mark_succeeded(terminal["job_id"], {})
    await queue.redis.expire(queue.status_key(active["job_id"]), 60)
    await queue.redis.expire(queue.source_key(active["job_id"]), 60)
    await queue.redis.expire(queue.dedupe_key(WorkType.ILLUST, 881), 60)
    assert await queue.protect_legacy_active() == 1
    assert await queue.redis.ttl(queue.status_key(active["job_id"])) == -1
    assert await queue.redis.ttl(queue.source_key(active["job_id"])) == -1
    assert await queue.redis.ttl(queue.dedupe_key(WorkType.ILLUST, 881)) == -1
    assert await queue.redis.ttl(queue.status_key(terminal["job_id"])) > 0
    assert await queue.protect_legacy_active() == 1


@pytest.mark.asyncio
async def test_batched_sync_protection_preserves_active_ttl(queue):
    from app.services.sync_jobs import SyncJobQueue
    sync = SyncJobQueue(queue.redis)
    active = await sync.enqueue(91)
    terminal = await sync.enqueue(92)
    await sync.mark_succeeded(terminal["job_id"], {})
    await queue.redis.expire(sync.status_key(active["job_id"]), 60)
    await queue.redis.expire(sync.dedupe_key(91), 60)
    assert await sync.protect_legacy_active() == 1
    assert await queue.redis.ttl(sync.status_key(active["job_id"])) == -1
    assert await queue.redis.ttl(sync.dedupe_key(91)) == -1
    assert await queue.redis.ttl(sync.status_key(terminal["job_id"])) > 0


@pytest.mark.asyncio
async def test_resource_recheck_pins_original_primary_identity(queue):
    original = await queue.enqueue(WorkType.NOVEL, 88102, source_id=1)
    pinned = await queue.enqueue(WorkType.NOVEL, 88102, primary_user_id="42")
    assert pinned["job_id"] == original["job_id"]
    assert pinned["primary_only"] == "1"
    assert pinned["required_account"] == "0" and pinned["required_user_id"] == "42"
    other = await queue.enqueue(WorkType.NOVEL, 88102, primary_user_id="99")
    assert other["job_id"] != pinned["job_id"]
    assert (await queue.get(pinned["job_id"]))["required_user_id"] == "42"


@pytest.mark.asyncio
async def test_media_worker_never_consumes_archive_priority(queue):
    from app.services.media_jobs import MediaJobQueue
    media = MediaJobQueue(queue.redis)
    assert media.priority_stream != queue.priority_stream
    job = await queue.enqueue(WorkType.NOVEL, 12345, priority="manual")
    local = await media.enqueue_preview(12345, 1)
    message, jid = await media.read_one("media-worker", block_ms=1)
    assert jid == local["job_id"]
    await media.ack(message)
    assert await queue.redis.xlen(queue.priority_stream) == 1
    message, jid = await queue.read_one("archive-worker", block_ms=1)
    assert jid == job["job_id"]


@pytest.mark.asyncio
async def test_exact_work_lookup_includes_namespaces_and_legacy_records(queue):
    novel = await queue.enqueue(WorkType.NOVEL, 9007199254740993)
    illust = await queue.enqueue(WorkType.MANGA, 9007199254740993)
    await queue.mark_succeeded(novel["job_id"], {})
    await queue.enqueue(WorkType.NOVEL, 9007199254740994)
    await queue.redis.delete(queue.work_lookup_key, queue.work_lookup_ready)
    assert not (await queue.search_jobs("9007199254740993"))["search_index_ready"]
    await queue.protect_legacy_active()
    found = await queue.search_jobs("9007199254740993")
    assert found["search_index_ready"]
    assert {j["job_id"] for j in found["items"]} == {novel["job_id"], illust["job_id"]}
    assert (await queue.search_jobs(novel["job_id"]))["items"][0]["status"] == "succeeded"
    assert len((await queue.search_jobs("9007199254740993", status="queued"))["items"]) == 1
    await queue.redis.delete(queue.status_key(novel["job_id"]))
    assert len((await queue.search_jobs("9007199254740993"))["items"]) == 1


@pytest.mark.asyncio
async def test_interrupted_pending_is_reclaimed_not_implicitly_successful(queue, monkeypatch):
    monkeypatch.setattr(queue.settings, "archive_job_claim_idle_ms", 1)
    job = await queue.enqueue(WorkType.NOVEL, 992112, priority="manual")
    message, jid = await queue.read_one("old-worker", block_ms=1)
    await queue.mark_running(jid, "old-worker")
    # Simulate abrupt process death: no ack, no success, no heartbeat.
    await asyncio.sleep(.02)
    recovered_message, recovered_id = await queue.read_one("new-worker", block_ms=1)
    assert recovered_message == message and recovered_id == job["job_id"]
    recovered = await queue.mark_running(recovered_id, "new-worker")
    assert recovered["status"] == "running" and recovered["attempts"] == 2
    await queue.mark_succeeded(recovered_id, {"source": "remote-created"})
    assert (await queue.get(recovered_id))["status"] == "succeeded"
    assert await queue.redis.zscore(queue.status_index_key("running"), recovered_id) is None
    assert await queue.redis.zscore(queue.status_index_key("succeeded"), recovered_id) is not None
    await queue.ack(recovered_message)
    assert await queue.redis.xlen(queue.priority_stream) == 0


@pytest.mark.asyncio
async def test_offline_audit_recovers_missing_priority_message_without_marking_success(queue):
    from scripts.audit_archive_queue import audit
    live = await queue.enqueue(WorkType.NOVEL, 7721)
    stranded = await queue.enqueue(WorkType.NOVEL, 7722, priority="manual")
    entries = await queue.redis.xrange(queue.priority_stream)
    await queue.redis.xdel(queue.priority_stream, entries[0][0])
    report = await audit(queue)
    assert report["missing_stream_count"] == 1
    assert report["missing_stream_examples"][0]["job_id"] == stranded["job_id"]
    assert report["requeued_existing_jobs"] == 0
    repaired = await audit(queue, repair=True)
    assert repaired["requeued_existing_jobs"] == 1
    assert (await queue.get(stranded["job_id"]))["status"] == "queued"
    assert (await audit(queue))["missing_stream_count"] == 0
    assert await queue.redis.xlen(queue.stream) == 1
    assert await queue.redis.xlen(queue.priority_stream) == 1
