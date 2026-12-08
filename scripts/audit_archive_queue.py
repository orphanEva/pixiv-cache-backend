"""Audit live archive job/Stream consistency without calling Pixiv.

Default is read-only. Repair is explicitly offline only: stop ALL API/worker
instances sharing the queue before invoking --repair --confirm-offline.
Never delete a message or fabricate a successful task.
"""
from __future__ import annotations

import argparse
import asyncio
import json

from app.core.config import get_settings
from app.core.redis_client import get_redis, close_redis
from app.services.archive_jobs import ArchiveJobQueue


async def audit(queue, *, repair=False):
    r = queue.redis
    # Stream entries include both unread and claimed/unacknowledged messages.
    # Keep job IDs only; use bounded Redis requests, not KEYS or a giant Lua loop.
    present = set()
    for stream in (queue.stream, queue.priority_stream):
        start = "-"
        while True:
            rows = await r.xrange(stream, min=start, max="+", count=1000)
            if not rows:
                break
            present.update(fields["job_id"] for _, fields in rows if fields.get("job_id"))
            start = "(" + rows[-1][0]
    missing = []
    missing_retry = []
    scanned = 0
    cursor = 0
    while True:
        cursor, keys = await r.scan(cursor=cursor, match=queue.status_prefix+"*", count=1000)
        ids = [(key, key[len(queue.status_prefix):]) for key in keys]
        ids = [(key, jid) for key,jid in ids if len(jid)==32 and all(c in "0123456789abcdef" for c in jid)]
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset+500]
            async with r.pipeline(transaction=False) as pipe:
                for key,jid in batch:
                    pipe.hmget(key, "status", "kind", "pixiv_id", "priority")
                    pipe.zscore(queue.retry_zset, jid)
                raw = await pipe.execute()
            for (_, jid), (state, kind, wid, priority), delayed in zip(batch, raw[::2], raw[1::2]):
                scanned += 1
                if state in {"queued", "running", "finalizing"} and jid not in present and delayed is None:
                    missing.append({"job_id":jid,"status":state,"kind":kind,"pixiv_id":wid,
                                    "priority":priority or "normal"})
                elif state == "retry_wait" and delayed is None:
                    missing_retry.append({"job_id":jid,"pixiv_id":wid,"kind":kind})
        if not cursor:
            break
    # SCAN can duplicate results; deduplicate by job_id.
    missing = list({row["job_id"]: row for row in missing}.values())
    missing_retry = list({row["job_id"]: row for row in missing_retry}.values())
    repaired = 0
    if repair:
        # Offline operator confirmation is essential: the scan is not an atomic
        # live snapshot. A heartbeat check is an additional guard, not proof.
        if await r.exists(get_settings().archive_worker_heartbeat_key):
            raise RuntimeError("Archive heartbeat still present. Stop all instances and wait for TTL expiry.")
        for row in missing:
            if row["kind"] not in {"novel","illust","manga","ugoira"} or not str(row["pixiv_id"]).isdigit():
                continue
            stream = queue.priority_stream if row["priority"]=="manual" else queue.stream
            script = """
local state = redis.call('HGET', KEYS[1], 'status')
if state ~= 'queued' and state ~= 'running' and state ~= 'finalizing' then return 0 end
if redis.call('EXISTS', KEYS[4]) == 1 then return -1 end
if redis.call('ZSCORE', KEYS[2], ARGV[1]) then return 0 end
redis.call('XADD', KEYS[3], '*', 'job_id', ARGV[1])
return 1
"""
            result = await r.eval(script,4,queue.status_key(row["job_id"]),queue.retry_zset,stream,
                                  get_settings().archive_worker_heartbeat_key,row["job_id"])
            if result == -1:
                raise RuntimeError("Archive worker started during repair; stop all instances and audit again")
            repaired += int(result)
    return {"scanned_job_hashes":scanned,"stream_job_ids":len(present),
            "missing_stream_count":len(missing),"missing_stream_examples":missing[:30],
            "missing_retry_count":len(missing_retry),"missing_retry_examples":missing_retry[:30],
            "requeued_existing_jobs":repaired,"repair":repair,
            "note":"Live audit is approximate. Repair only restores existing active hashes; expired hashes and missing retry records require separate review."}


async def main(args):
    try:
        result = await audit(ArchiveJobQueue(get_redis()), repair=args.repair)
        print(json.dumps(result,ensure_ascii=False,indent=2))
    finally:
        await close_redis()


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair",action="store_true",help="Offline only: republish orphan active job IDs")
    parser.add_argument("--confirm-offline",action="store_true",help="Confirm every API and worker using this Redis queue is stopped")
    args=parser.parse_args()
    if args.repair and not args.confirm_offline:
        parser.error("--repair requires --confirm-offline")
    asyncio.run(main(args))
