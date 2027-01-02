"""Bounded V10 archive handoff, account-pinned and independent of V9.

Atomic admission, active deduplication, leased claims and fenced completion.
A producer may checkpoint its page only after queued/duplicate. A consumer
must re-check live disk policy and subscription/access rules before downloads.
Redis persistence is required; full scans can replay lost handoffs.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import uuid

from app.queues.compression import CLAIM, RENEW, FINISH, DEFER
from app.repositories.v10_archive import namespace

PAUSE_KEY = 'pixiv:v10:{sync}:paused'
PAUSE_REASON_KEY = 'pixiv:v10:{sync}:pause-reason'
ENQUEUE = '''
if redis.call('GET',KEYS[8])~='0' then return 'paused' end
local id=ARGV[1]
if redis.call('HEXISTS',KEYS[3],id)==1 then
  local incoming=cjson.decode(ARGV[3])
  local existing=cjson.decode(redis.call('HGET',KEYS[12],id))
  local running=redis.call('ZSCORE',KEYS[4],id)
  if incoming.repair and running and not existing.repair then return 'repair_busy' end
  if incoming.recheck and not running then
    existing.recheck=true
    existing.manual_recheck=existing.manual_recheck or incoming.manual_recheck or false
    existing.repair=existing.repair or incoming.repair or false
    existing.public_confirmed=false
    redis.call('HSET',KEYS[12],id,cjson.encode(existing))
  end
  return 'duplicate'
end
if redis.call('HLEN',KEYS[3])>=tonumber(ARGV[2]) then return 'full' end
redis.call('HDEL',KEYS[13],id)
redis.call('HSET',KEYS[12],id,ARGV[3])
redis.call('HSET',KEYS[3],id,'1')
redis.call('ZADD',KEYS[1],redis.call('INCR',KEYS[5]),id)
return 'queued'
'''
# Same tested lease protocol, but missing pause key means paused.
ARCHIVE_CLAIM = CLAIM.replace("=='1'", "~='0'", 1).replace(
    "return {id,token,redis.call('HGET',KEYS[10],id) or '0'}",
    "return {id,token,redis.call('HGET',KEYS[12],id),redis.call('HGET',KEYS[10],id) or '0'}")
ARCHIVE_FINISH = FINISH.replace("redis.call('HDEL',KEYS[11],id) end",
                               "redis.call('HDEL',KEYS[11],id); redis.call('HDEL',KEYS[12],id) end").replace(
    "return 1","redis.call('HDEL',KEYS[13],id); return 1")


# Separate metadata preserves compatibility with earlier code and payloads.
ARCHIVE_DEFER = DEFER.replace(
    "return 1", "redis.call('HSET',KEYS[13],id,ARGV[6]); return 1")


def positive_id(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit() or not 0 < int(value) < 10**32:
        raise ValueError('Invalid Pixiv ID')
    return str(int(value))


def decode(value):
    return value.decode() if isinstance(value, bytes) else value


class SyncControl:
    def __init__(self, redis):
        self.redis = redis

    async def paused(self):
        return decode(await self.redis.get(PAUSE_KEY)) != '0'

    async def reason(self):
        if not await self.paused():return None
        return decode(await self.redis.get(PAUSE_REASON_KEY)) or 'operator_pause'

    async def set_paused(self, paused: bool, *, reason='operator_pause'):
        if type(paused) is not bool:
            raise ValueError('Expected boolean pause state')
        if reason not in ('operator_pause','authentication_failed','account_mismatch'):
            raise ValueError('Invalid sync pause reason')
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(PAUSE_KEY, '1' if paused else '0')
            if paused:pipe.set(PAUSE_REASON_KEY, reason)
            else:pipe.delete(PAUSE_REASON_KEY)
            await pipe.execute()


@dataclass(frozen=True)
class ArchiveClaim:
    key: str
    token: str
    account_id: str
    kind: str
    pixiv_id: int
    author_id: str
    work_type: str
    attempts: int = 0
    public_confirmed: bool = False
    recheck: bool = False
    manual_recheck: bool = False
    repair: bool = False


class ArchiveDispatchQueue:
    def __init__(self, redis, *, max_pending=10_000, lease_ms=120_000):
        if not 1 <= max_pending <= 100_000 or not 100 <= lease_ms <= 3_600_000:
            raise ValueError('Invalid archive queue limits')
        self.redis, self.max_pending, self.lease_ms = redis, max_pending, lease_ms
        prefix = 'pixiv:v10:{sync}:archive:'
        self.keys = [prefix + k for k in ('ready','reserved_lane','active','running','seq','tokens','streak')] + [PAUSE_KEY, prefix+'delayed', prefix+'attempts', prefix+'failed', prefix+'payload', prefix+'delay_reason']

    async def enqueue(self, *, account_id, work_type, pixiv_id, author_id, public_confirmed=False, recheck=False, manual_recheck=False, repair=False):
        if type(public_confirmed) is not bool or type(recheck) is not bool or type(manual_recheck) is not bool or type(repair) is not bool or (manual_recheck and not recheck) or (repair and not manual_recheck):
            raise ValueError("Invalid archive routing flags")
        account, wid, aid = map(positive_id, (account_id, pixiv_id, author_id))
        kind = namespace(work_type)
        typ = getattr(work_type, 'value', work_type)
        key = f'{account}:{kind}:{wid}'
        payload = json.dumps(dict(account_id=account, kind=kind, pixiv_id=wid, author_id=aid, work_type=typ, public_confirmed=public_confirmed, recheck=recheck, manual_recheck=manual_recheck, repair=repair), separators=(',', ':'))
        return decode(await self.redis.eval(ENQUEUE, len(self.keys), *self.keys, key, self.max_pending, payload))

    async def claim(self):
        row = await self.redis.eval(ARCHIVE_CLAIM, len(self.keys), *self.keys, uuid.uuid4().hex, self.lease_ms)
        if not row:
            return None
        key, token, payload, attempts = map(decode, row)
        data=json.loads(payload)
        data["pixiv_id"]=int(data["pixiv_id"])
        return ArchiveClaim(key, token, **data, attempts=int(attempts))

    async def renew(self, claim):
        return bool(await self.redis.eval(RENEW, len(self.keys), *self.keys, claim.key, claim.token, self.lease_ms))

    async def finish(self, claim, *, retry=False):
        return bool(await self.redis.eval(ARCHIVE_FINISH, len(self.keys), *self.keys, claim.key, claim.token, '1' if retry else '0'))

    async def defer(self,claim,*,delay_ms,failure=False,reason=None):
        if not 1<=delay_ms<=86_400_000:
            raise ValueError('Invalid archive retry delay')
        return bool(await self.redis.eval(ARCHIVE_DEFER,len(self.keys),*self.keys,claim.key,claim.token,
                                          delay_ms,'1' if failure else '0','', (reason or '')[:80]))

    async def status(self):
        return dict(queued=await self.redis.zcard(self.keys[0]), running=await self.redis.zcard(self.keys[3]),
                    delayed=await self.redis.zcard(self.keys[8]),paused=await SyncControl(self.redis).paused())

    async def details(self, limit=30):
        """Read up to limit entries per lane; never enumerate the entire queue."""
        if not 1 <= limit <= 100:
            raise ValueError("Invalid monitor page size")
        result={}
        for state,index in (("queued",0),("running",3),("delayed",8)):
            rows=await self.redis.zrange(self.keys[index],0,limit-1,withscores=True)
            items=[]
            if rows:
                ids=[key for key,_ in rows]
                payloads=await self.redis.hmget(self.keys[11],ids)
                attempts=await self.redis.hmget(self.keys[9],ids)
                reasons=await self.redis.hmget(self.keys[12],ids) if state=="delayed" else [None]*len(ids)
                for (key,score),payload,attempt,reason in zip(rows,payloads,attempts,reasons):
                    if not payload:continue
                    data=json.loads(payload)
                    item={k:data[k] for k in ("pixiv_id","author_id","work_type","recheck","repair") if k in data}
                    item.update(key=decode(key),attempts=int(attempt or 0))
                    if state=="delayed":
                        item.update(retry_at=score/1000,reason=decode(reason) or None)
                    elif state=="running":
                        item.update(lease_until=score/1000)
                    items.append(item)
            result[state]=items
        return result
