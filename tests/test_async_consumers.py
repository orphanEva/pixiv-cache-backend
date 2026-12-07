import asyncio
from types import SimpleNamespace
import pytest
import fakeredis.aioredis
from app.core.errors import PixivUnavailableError
from app.core.pixiv_rate_limit import PixivRateLimiter, response_is_challenge
from app.workers.async_pool import run_consumer_pool, slot_consumer, slot_heartbeat


@pytest.mark.asyncio
async def test_manual_gate_shared_and_resume_preserves_cooldown():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    a = PixivRateLimiter(redis, credential="test", interval_seconds=.01, cooldown_seconds=1)
    b = PixivRateLimiter(redis, credential="test", interval_seconds=.01, cooldown_seconds=1)
    try:
        await a.penalize("2")
        await a.pause("challenge")
        assert (await b.status())["state"] == "manual_pause"
        with pytest.raises(PixivUnavailableError, match="paused"):
            await b.wait()
        stop = asyncio.Event()
        stop.set()
        assert not await b.wait_for_consumer(stop)
        await b.resume()
        assert (await a.status())["state"] == "cooldown"
    finally:
        await redis.aclose()


def test_challenge_is_not_ordinary_forbidden():
    assert response_is_challenge(SimpleNamespace(headers={"cf-mitigated":"challenge"}))
    assert not response_is_challenge(SimpleNamespace(headers={},status_code=403))
    assert slot_consumer("worker",1) != slot_consumer("worker",0)
    assert slot_heartbeat("heart",1) != slot_heartbeat("heart",0)


@pytest.mark.asyncio
async def test_consumer_lanes_overlap_and_stop():
    started = set()
    all_started = asyncio.Event()
    class Lane:
        def __init__(self, i):
            self.consumer = str(i)
            self.stop_event = asyncio.Event()
            self.client = SimpleNamespace(api=SimpleNamespace(requests=SimpleNamespace(close=lambda: None)))
        async def run(self):
            started.add(self.consumer)
            if len(started)==2:
                all_started.set()
            await self.stop_event.wait()
        def stop(self):
            self.stop_event.set()
    lanes = [Lane(1), Lane(2)]
    task = asyncio.create_task(run_consumer_pool(lanes))
    await asyncio.wait_for(all_started.wait(), 1)
    lanes[0].stop()
    await asyncio.wait_for(task, 1)
    assert lanes[1].stop_event.is_set()
