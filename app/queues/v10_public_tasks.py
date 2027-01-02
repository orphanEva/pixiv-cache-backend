"""Durable bounded public author job handoff, using existing lease primitives."""
from dataclasses import dataclass
import uuid

from app.queues.compression import ENQUEUE, CLAIM, RENEW, FINISH, DEFER
from app.queues.v10_archive_dispatch import PAUSE_KEY, positive_id, decode


@dataclass(frozen=True)
class PublicClaim:
    key: str
    token: str
    attempts: int

    @property
    def kind(self):
        return self.key.split(':',1)[0]

    @property
    def target(self):
        return self.key.split(':',1)[1]


class PublicTaskQueue:
    def __init__(self,redis,capacity=10000,lease_ms=120000):
        if not 1<=capacity<=100000 or not 100<=lease_ms<=3600000:
            raise ValueError('Invalid public task queue bounds')
        self.redis,self.capacity,self.lease_ms=redis,capacity,lease_ms
        self.keys=[f'pixiv:v10:{{sync}}:public:{k}' for k in
                   ('ready','backfill','active','running','seq','tokens','streak')]+[PAUSE_KEY]+[
                       f'pixiv:v10:{{sync}}:public:{k}' for k in ('delayed','attempts','failed')]

    async def enqueue(self,kind,target):
        if kind not in ('subscription','profile'):
            raise ValueError('Invalid public task type')
        key=f'{kind}:{positive_id(target)}'
        script="if redis.call('GET',KEYS[8])~='0' then return 'paused' end\n"+ENQUEUE
        return decode(await self.redis.eval(script,len(self.keys),*self.keys,key,2 if kind=='profile' else 1,self.capacity))

    async def claim(self):
        row=await self.redis.eval(CLAIM.replace("=='1'","~='0'",1),
                                  len(self.keys),*self.keys,uuid.uuid4().hex,self.lease_ms)
        return PublicClaim(decode(row[0]),decode(row[1]),int(row[2])) if row else None

    async def renew(self,claim):
        return bool(await self.redis.eval(RENEW,len(self.keys),*self.keys,claim.key,claim.token,self.lease_ms))

    async def finish(self,claim):
        return bool(await self.redis.eval(FINISH,len(self.keys),*self.keys,claim.key,claim.token,'0'))

    async def defer(self,claim,delay_ms=5000):
        return bool(await self.redis.eval(DEFER,len(self.keys),*self.keys,claim.key,claim.token,delay_ms,'0',''))

    async def status(self):
        async with self.redis.pipeline(transaction=True) as p:
            p.zcard(self.keys[0]).zcard(self.keys[1]).zcard(self.keys[3]).zcard(self.keys[8])
            a,b,c,d=await p.execute()
        return dict(queued=a+b,running=c,delayed=d,capacity=self.capacity)


class ProducerWatermark:
    """Hysteresis for runnable archive work; delayed jobs still count against capacity."""
    LUA="""
local count=redis.call('ZCARD',KEYS[1])+redis.call('ZCARD',KEYS[2])+redis.call('ZCARD',KEYS[3])
local draining=redis.call('GET',KEYS[4])=='1'
if count>=tonumber(ARGV[1]) then draining=true
elseif count<=tonumber(ARGV[2]) then draining=false end
redis.call('SET',KEYS[4],draining and '1' or '0')
return {count,draining and 1 or 0}
"""
    def __init__(self,archive,low=None):
        self.archive=archive
        self.high=archive.max_pending
        self.low=max(0,self.high*3//10) if low is None else low
        if not 0<=self.low<self.high:raise ValueError('Invalid archive low watermark')
        self.keys=[archive.keys[0],archive.keys[1],archive.keys[3],'pixiv:v10:{sync}:producer:draining']

    async def state(self):
        count,drain=await self.archive.redis.eval(self.LUA,4,*self.keys,self.high,self.low)
        return dict(runnable=int(count),high=self.high,low=self.low,draining=bool(drain))
