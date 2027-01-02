import json
import logging
import fakeredis.aioredis

from app.services.v10_monitor import RuntimeMonitor, update, HISTORY_KEY
from app.queues.v10_archive_dispatch import ArchiveDispatchQueue, SyncControl
from app.queues.compression import CompressionQueue


async def test_monitor_context_and_bounded_sanitized_history(caplog):
    monitor=RuntimeMonitor(history_limit=2)
    redis=fakeredis.aioredis.FakeRedis()
    try:
        with monitor.scope("archive_0"):
            update(phase="downloading", account_id="42", pixiv_id="99", page_total=4,
                   page_done=2, refresh_token="should-never-appear")
            snap=monitor.snapshot()
            assert snap["active"][0]["page_done"]==2
            assert snap["active"][0]["account_id"]=="42"
            monitor.finish("archive_0","archived")
        assert not monitor.active
        with caplog.at_level(logging.WARNING,logger="app.v10.monitor"):
            for _ in range(5):
                with monitor.scope("compression_0"):
                    try:
                        raise ValueError("secret-password")
                    except ValueError as exc:
                        monitor.finish("compression_0",exc=exc)
            assert "secret-password" not in caplog.text
            assert "ValueError" in caplog.text
            assert "test_v10_monitor.py" in caplog.text
            assert caplog.text.count("outcome=error")==1
        await monitor.flush(redis)
        assert await redis.llen(HISTORY_KEY)==2
        assert 0<await redis.ttl(HISTORY_KEY)<=86400
        assert len(await RuntimeMonitor().history(redis))==2
        assert "should-never-appear" not in json.dumps(await monitor.history(redis))
    finally:
        await redis.aclose()


async def test_archive_queue_details_legacy_and_deferred():
    redis=fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        q=ArchiveDispatchQueue(redis)
        await SyncControl(redis).set_paused(False)
        assert await q.enqueue(account_id=10,work_type="manga",pixiv_id=99,author_id=12)=="queued"
        c=await q.claim()
        assert (await q.details())["running"][0]["pixiv_id"]=="99"
        assert await q.defer(c,delay_ms=1000,reason="secondary_images_not_ready")
        d=(await q.details())["delayed"][0]
        assert d["reason"]=="secondary_images_not_ready"
        assert d["attempts"]==0
        # Force only the test task due. The claim remains compatible with the original payload.
        await redis.zadd(q.keys[8],{c.key:0})
        c2=await q.claim()
        assert c2.pixiv_id==99
        assert await q.finish(c2)
        assert not (await q.details())["running"]
        assert not await redis.hexists(q.keys[11],c.key)
        assert not await redis.hexists(q.keys[12],c.key)
    finally:
        await redis.aclose()


async def test_compression_detail_reason_fenced_and_cleanup():
    redis=fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        q=CompressionQueue(redis)
        await q.enqueue(10)
        c=await q.claim()
        assert await q.defer(c,delay_ms=1000,detail="ValueError",failure=True)
        row=(await q.details())["delayed"][0]
        assert row["reason"]=="ValueError" and row["attempts"]==1
        await redis.zadd(q.keys[8],{"10":0})
        c2=await q.claim()
        assert not await q.defer(c,delay_ms=1000,detail="stale")
        assert await q.finish(c2)
        assert not await redis.hexists(q.keys[11],"10")
    finally:
        await redis.aclose()
