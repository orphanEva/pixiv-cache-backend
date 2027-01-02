"""Independent bounded, lease-based V10 compression queue.

Only local work_version_files IDs cross Redis. Work metadata and filesystem
paths are resolved from MySQL after claiming. All transitions are atomic.
Uses Redis time and a fencing token checked on renew/finish. Expired jobs are
reclaimed at most 128 at a time; a worker must independently hold the
filesystem publication lock when converting.
"""
from __future__ import annotations
import uuid
from dataclasses import dataclass

# Priority scores are FIFO sequence within priority, rather than timestamps
# whose collisions would bias numeric IDs. One low lane claim after 3 others.
ENQUEUE = '''
local id=ARGV[1]
if redis.call('HEXISTS',KEYS[3],id)==1 then return 'duplicate' end
if redis.call('HLEN',KEYS[3])>=tonumber(ARGV[3]) then return 'full' end
local n=redis.call('INCR',KEYS[5]); local lane=tonumber(ARGV[2]);
redis.call('HSET',KEYS[3],id,tostring(lane));
redis.call('ZADD',KEYS[lane],n,id); return 'queued'
'''
CLAIM = '''
if redis.call('GET',KEYS[8])=='1' then return {} end
local t=redis.call('TIME'); local now=tonumber(t[1])*1000+math.floor(tonumber(t[2])/1000)
local due=redis.call('ZRANGEBYSCORE',KEYS[9],'-inf',now,'LIMIT',0,128)
for _,id in ipairs(due) do
  local lane=tonumber(redis.call('HGET',KEYS[3],id))
  if lane==1 or lane==2 then redis.call('ZADD',KEYS[lane],redis.call('INCR',KEYS[5]),id) end
  redis.call('ZREM',KEYS[9],id)
end
local expired=redis.call('ZRANGEBYSCORE',KEYS[4],'-inf',now,'LIMIT',0,128)
for _,id in ipairs(expired) do
  local lane=tonumber(redis.call('HGET',KEYS[3],id));
  if lane==1 or lane==2 then redis.call('ZADD',KEYS[lane],redis.call('INCR',KEYS[5]),id) end
  redis.call('ZREM',KEYS[4],id); redis.call('HDEL',KEYS[6],id)
end
local lane=1; local streak=tonumber(redis.call('GET',KEYS[7]) or '0')
if redis.call('ZCARD',KEYS[2])>0 and (streak>=3 or redis.call('ZCARD',KEYS[1])==0) then lane=2 end
local entry=redis.call('ZPOPMIN',KEYS[lane],1)
if #entry==0 then return {} end
local id=entry[1]; local token=ARGV[1];
redis.call('HSET',KEYS[6],id,token); redis.call('ZADD',KEYS[4],now+tonumber(ARGV[2]),id)
if lane==1 then redis.call('SET',KEYS[7],math.min(3,streak+1)) else redis.call('SET',KEYS[7],0) end
return {id,token,redis.call('HGET',KEYS[10],id) or '0'}
'''
RENEW = '''
local id=ARGV[1]; if redis.call('HGET',KEYS[6],id)~=ARGV[2] then return 0 end
local t=redis.call('TIME'); local now=tonumber(t[1])*1000+math.floor(tonumber(t[2])/1000)
local expires=tonumber(redis.call('ZSCORE',KEYS[4],id) or '0'); if expires<=now then return 0 end
redis.call('ZADD',KEYS[4],now+tonumber(ARGV[3]),id); return 1
'''
FINISH = '''
local id=ARGV[1]; if redis.call('HGET',KEYS[6],id)~=ARGV[2] then return 0 end
local t=redis.call('TIME'); local now=tonumber(t[1])*1000+math.floor(tonumber(t[2])/1000)
local expires=tonumber(redis.call('ZSCORE',KEYS[4],id) or '0'); if expires<=now then return 0 end
local lane=tonumber(redis.call('HGET',KEYS[3],id));
redis.call('ZREM',KEYS[4],id); redis.call('HDEL',KEYS[6],id)
if ARGV[3]=='1' then
  if lane==1 or lane==2 then redis.call('ZADD',KEYS[lane],redis.call('INCR',KEYS[5]),id) end
else redis.call('HDEL',KEYS[3],id); redis.call('HDEL',KEYS[10],id); redis.call('HDEL',KEYS[11],id) end
return 1
'''

# Defer and hold are fenced like finish. Failed compression IDs remain active
# and count against the bounded capacity until explicitly requeued.
DEFER = """
local id=ARGV[1]; if redis.call('HGET',KEYS[6],id)~=ARGV[2] then return 0 end
local t=redis.call('TIME'); local now=tonumber(t[1])*1000+math.floor(tonumber(t[2])/1000)
local expires=tonumber(redis.call('ZSCORE',KEYS[4],id) or '0'); if expires<=now then return 0 end
redis.call('ZREM',KEYS[4],id); redis.call('HDEL',KEYS[6],id)
if ARGV[4]=='1' then redis.call('HINCRBY',KEYS[10],id,1) end
if ARGV[5]~='' then redis.call('HSET',KEYS[11],id,ARGV[5])
else redis.call('ZADD',KEYS[9],now+tonumber(ARGV[3]),id) end
return 1
"""
RETRY_FAILED = """
local id=ARGV[1]
if redis.call('HEXISTS',KEYS[11],id)==0 then return 0 end
local lane=tonumber(redis.call('HGET',KEYS[3],id))
if lane~=1 and lane~=2 then return 0 end
redis.call('HDEL',KEYS[11],id); redis.call('HDEL',KEYS[10],id)
redis.call('ZADD',KEYS[lane],redis.call('INCR',KEYS[5]),id)
return 1
"""


# Dedicated reason hash is bounded by active IDs; keep archive Lua unchanged.
COMPRESSION_ENQUEUE = ENQUEUE.replace("local n=redis.call", "redis.call('HDEL',KEYS[12],id); local n=redis.call",1)
COMPRESSION_DEFER = DEFER.replace("return 1", "redis.call('HSET',KEYS[12],id,ARGV[6]); return 1")
COMPRESSION_FINISH = FINISH.replace("return 1", "redis.call('HDEL',KEYS[12],id); return 1")


@dataclass(frozen=True)
class Claim:
    file_id: int
    token: str
    attempts: int = 0


class CompressionQueue:
    def __init__(self, redis, *, max_pending=3000, lease_ms=120_000, default_paused=False):
        if not 1 <= max_pending <= 100_000 or not 100 <= lease_ms <= 3_600_000:
            raise ValueError('Invalid queue size/lease')
        self.redis = redis
        self.max_pending = max_pending
        self.lease_ms = lease_ms
        self.default_paused = default_paused
        # Same Redis cluster slot; deliberately never use old pixiv:* keys.
        self.keys = [f'pixiv:v10:{{compression}}:{name}' for name in ('normal','backfill','active','running','seq','tokens','streak','paused','delayed','attempts','failed','delay_reason')]

    async def enqueue(self, file_id: int, *, backfill=False):
        if type(file_id) is not int or file_id <= 0:
            raise ValueError('Expected positive local file ID')
        result = await self.redis.eval(COMPRESSION_ENQUEUE, len(self.keys), *self.keys, str(file_id), 2 if backfill else 1, self.max_pending)
        return result.decode() if isinstance(result,bytes) else result

    async def claim(self):
        script = CLAIM.replace("=='1'", "~='0'", 1) if self.default_paused else CLAIM
        result = await self.redis.eval(script, len(self.keys), *self.keys, uuid.uuid4().hex, self.lease_ms)
        if not result:
            return None
        return Claim(int(result[0]), result[1].decode() if isinstance(result[1],bytes) else result[1], int(result[2]))

    async def renew(self, claim):
        return bool(await self.redis.eval(RENEW, len(self.keys), *self.keys, str(claim.file_id), claim.token, self.lease_ms))

    async def finish(self, claim, *, retry=False):
        return bool(await self.redis.eval(COMPRESSION_FINISH, len(self.keys), *self.keys, str(claim.file_id), claim.token, '1' if retry else '0'))

    async def defer(self, claim, *, delay_ms, failure=False, hold_reason=None, detail=None):
        if not 1 <= delay_ms <= 86_400_000:
            raise ValueError('Invalid retry delay')
        reason = (hold_reason or '')[:64]
        return bool(await self.redis.eval(COMPRESSION_DEFER,len(self.keys),*self.keys,str(claim.file_id),claim.token,
                                          delay_ms,'1' if failure else '0',reason,(detail or reason)[:80]))

    async def retry_failed(self,file_id):
        if type(file_id) is not int or file_id<=0:
            raise ValueError('Invalid file ID')
        return bool(await self.redis.eval(RETRY_FAILED,len(self.keys),*self.keys,str(file_id)))

    async def failed(self, cursor=0, count=100):
        if not 1<=count<=500:
            raise ValueError('Invalid failure page size')
        cursor, rows=await self.redis.hscan(self.keys[10],cursor=cursor,count=count)
        return {'next_cursor':cursor,'items':[{'file_id':int(k),'reason':v.decode() if isinstance(v,bytes) else v} for k,v in rows.items()]}

    async def pause(self, paused=True):
        # Does not interrupt current file or clear any pending work.
        await self.redis.set(self.keys[7], '1' if paused else '0')

    async def admission_snapshot(self):
        # One atomic snapshot. Active includes queued, running, delayed and
        # held IDs. Also distinguish held failures for operator intervention.
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.get(self.keys[7]).hlen(self.keys[2]).hlen(self.keys[10])
            p, active, failed = await pipe.execute()
        paused = p not in ('0',b'0') if self.default_paused else p in ('1',b'1')
        return paused, active, failed

    async def status(self):
        a,b,c,p = await self.redis.zcard(self.keys[0]), await self.redis.zcard(self.keys[1]), await self.redis.zcard(self.keys[3]), await self.redis.get(self.keys[7])
        return {'normal':a,'backfill':b,'running':c,'delayed':await self.redis.zcard(self.keys[8]),
                'failed':await self.redis.hlen(self.keys[10]),'paused':p not in ('0',b'0') if self.default_paused else p in ('1',b'1')}

    async def details(self, limit=30):
        if not 1 <= limit <= 100:
            raise ValueError("Invalid monitor page size")
        result={}
        for state,index in (("normal",0),("backfill",1),("running",3),("delayed",8)):
            rows=await self.redis.zrange(self.keys[index],0,limit-1,withscores=True)
            items=[]
            if rows:
                ids=[key for key,_ in rows]
                attempts=await self.redis.hmget(self.keys[9],ids)
                reasons=await self.redis.hmget(self.keys[11],ids) if state=="delayed" else [None]*len(ids)
                for (key,score),attempt,reason in zip(rows,attempts,reasons):
                    item={"file_id":int(key),"attempts":int(attempt or 0)}
                    if state=="delayed":
                        item.update(retry_at=score/1000,reason=reason.decode() if isinstance(reason,bytes) else reason or None)
                    elif state=="running":item.update(lease_until=score/1000)
                    items.append(item)
            result[state]=items
        return result
