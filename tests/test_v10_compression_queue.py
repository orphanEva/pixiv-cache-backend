import asyncio
import pytest
from app.queues.compression import CompressionQueue

@pytest.mark.asyncio
async def test_dedup_capacity_and_pause(maintenance_redis):
    q = CompressionQueue(maintenance_redis, max_pending=2)
    assert await q.enqueue(1) == 'queued'
    assert await q.enqueue(1) == 'duplicate'
    assert await q.enqueue(2,backfill=True) == 'queued'
    assert await q.enqueue(3) == 'full'
    await q.pause()
    assert await q.claim() is None
    assert (await q.status())['normal'] == 1
    await q.pause(False)
    first = await q.claim()
    assert first.file_id == 1 and await q.renew(first)
    assert await q.enqueue(3) == 'full'
    assert await q.finish(first)
    assert not await q.finish(first)
    assert await q.enqueue(3) == 'queued'

@pytest.mark.asyncio
async def test_lease_expiry_and_fairness(maintenance_redis):
    q = CompressionQueue(maintenance_redis,lease_ms=100)
    for i in range(1,6):
        await q.enqueue(i)
    await q.enqueue(99,backfill=True)
    expected=[1,2,3,99]
    for i in expected:
        c=await q.claim(); assert c.file_id==i; assert await q.finish(c)
    old=await q.claim(); assert old.file_id==4
    await asyncio.sleep(.18)
    assert not await q.renew(old)
    other=await q.claim(); assert other.file_id==5
    assert await q.finish(other)
    current=await q.claim(); assert current.file_id==4 and current.token!=old.token
    assert not await q.finish(old)
    assert await q.finish(current,retry=True)
    assert (await q.claim()).file_id==4
