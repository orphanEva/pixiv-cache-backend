import dataclasses
import fakeredis.aioredis
import pytest

from app.queues.v10_archive_dispatch import ArchiveDispatchQueue, SyncControl
from app.queues.v10_public_tasks import PublicTaskQueue, ProducerWatermark


@pytest.mark.asyncio
async def test_public_queue_dedup_pause_capacity_and_fencing():
    r=fakeredis.aioredis.FakeRedis()
    try:
        q=PublicTaskQueue(r,capacity=2)
        control=SyncControl(r)
        assert await q.enqueue('subscription',1)=='paused'
        assert await q.claim() is None
        await control.set_paused(False)
        assert await q.enqueue('subscription',1)=='queued'
        assert await q.enqueue('subscription',1)=='duplicate'
        assert await q.enqueue('profile',1)=='queued'
        assert await q.enqueue('profile',2)=='full'
        claim=await q.claim()
        assert claim.kind=='subscription'
        assert not await q.finish(dataclasses.replace(claim,token='old'))
        assert await q.renew(claim)
        assert await q.defer(claim,60000)
        assert (await q.status())['delayed']==1
        await control.set_paused(True)
        assert await q.claim() is None
        await control.set_paused(False)
        profile=await q.claim()
        assert profile.kind=='profile'
        assert await q.finish(profile)
        assert await q.enqueue('profile',2)=='queued'
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_producer_watermark_hysteresis():
    r=fakeredis.aioredis.FakeRedis()
    try:
        q=ArchiveDispatchQueue(r,max_pending=3)
        await SyncControl(r).set_paused(False)
        w=ProducerWatermark(q,low=1)
        for wid in (1,2,3):
            assert await q.enqueue(account_id=10,work_type='illust',pixiv_id=wid,author_id=1)=='queued'
        assert (await w.state())==dict(runnable=3,high=3,low=1,draining=True)
        claim=await q.claim()
        assert (await w.state())['runnable']==3
        assert await q.defer(claim,delay_ms=60000)
        assert (await ProducerWatermark(q,low=1).state())['draining']
        assert await q.finish(await q.claim())
        assert (await w.state())==dict(runnable=1,high=3,low=1,draining=False)
    finally:
        await r.aclose()
