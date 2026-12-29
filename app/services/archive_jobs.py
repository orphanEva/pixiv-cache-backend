from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from redis.exceptions import ResponseError

from app.core.config import get_settings
from app.core.logging import redact
from app.models.work import WorkType


logger = logging.getLogger(__name__)

JOB_STATUSES = (
    "queued",
    "running",
    "finalizing",
    "retry_wait",
    "succeeded",
    "failed",
    "dead",
)
SOURCE_MERGE_STATUSES = {"queued", "running", "retry_wait"}
ACTIVE_STATUSES = {"queued", "running", "finalizing", "retry_wait"}


def utc_iso() -> str:
    """返回带 UTC 时区的 ISO 时间字符串，供 Redis 任务状态记录使用。"""
    return datetime.now(timezone.utc).isoformat()


def normalize_job_kind(kind: WorkType) -> WorkType:
    """把漫画和 Ugoira 统一归入现有插画归档任务类型。"""
    return WorkType.NOVEL if kind == WorkType.NOVEL else WorkType.ILLUST


class ArchiveJobQueue:
    """Redis Stream 归档任务队列。

    负责持久任务状态、作品级去重、来源合并、指数退避重试、死信记录以及
    任务查询索引。媒体下载仍由 archive worker 执行。
    """

    def __init__(self, redis_client) -> None:
        """绑定 Redis 客户端并加载归档任务相关配置。"""
        self.redis = redis_client
        self.settings = get_settings()
        self.stream = self.settings.archive_job_stream
        self.priority_stream = self.stream + ':priority'
        self._priority_streak = 0
        self.group = self.settings.archive_job_group
        self.status_prefix = self.settings.archive_job_status_prefix
        self.dedupe_prefix = self.settings.archive_job_dedupe_prefix
        self.retry_zset = self.settings.archive_job_retry_zset
        self.index_zset = self.settings.archive_job_index_zset
        self.status_index_prefix = self.settings.archive_job_status_index_prefix
        self.dead_stream = self.settings.archive_job_dead_stream
        self._group_ready = False
        self.work_lookup_enabled = True

    @property
    def work_lookup_key(self):
        return self.index_zset + ":work_lookup:v1"

    @property
    def work_lookup_expiry(self):
        return self.work_lookup_key + ":expires"

    @property
    def work_lookup_ready(self):
        return self.work_lookup_key + ":ready"

    @staticmethod
    def lookup_member(kind, pixiv_id, job_id):
        return f"{int(pixiv_id)}:{normalize_job_kind(WorkType(kind)).value}:{job_id}"

    async def ensure_group(self) -> None:
        """确保 Redis Stream consumer group 已存在。"""
        if self._group_ready:
            return
        for stream in (self.stream, self.priority_stream):
            try:
                await self.redis.xgroup_create(stream, self.group, id="0-0", mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
        self._group_ready = True

    def _stream_ref(self, stream_id: str) -> tuple[str, str]:
        if stream_id.startswith("priority/"):
            return self.priority_stream, stream_id[len("priority/"):]
        return self.stream, stream_id

    def status_key(self, job_id: str) -> str:
        """返回任务状态 Hash 的 Redis key。"""
        return f"{self.status_prefix}{job_id}"

    def source_key(self, job_id: str) -> str:
        """返回任务来源 ID 集合的 Redis key。"""
        return f"{self.status_key(job_id)}:sources"

    def dedupe_key(self, kind: WorkType, pixiv_id: int) -> str:
        """返回作品级去重 key。"""
        normalized = normalize_job_kind(kind)
        return f"{self.dedupe_prefix}{normalized.value}:{pixiv_id}"

    def status_index_key(self, status: str) -> str:
        """返回指定任务状态对应的有序索引 key。"""
        return f"{self.status_index_prefix}{status}"

    @staticmethod
    def _source_values(
        source_id: int | None,
        source_ids: Iterable[int] | None,
    ) -> list[int]:
        """规范化并去重同步来源 ID。"""
        values = set()
        if source_id is not None:
            values.add(int(source_id))
        if source_ids:
            values.update(int(value) for value in source_ids)
        return sorted(value for value in values if value > 0)

    async def _attach_sources_if_active(
        self,
        job_id: str,
        source_ids: Iterable[int],
    ) -> bool:
        """仅在任务仍可合并时原子追加来源 ID。

        finalizing 之后不再允许并入旧任务，避免来源在最终落库边界丢失。
        """
        values = list(source_ids)
        script = f"""
local status = redis.call('HGET', KEYS[1], 'status')
if not status or not ({' or '.join([f"status == '{item}'" for item in sorted(SOURCE_MERGE_STATUSES)])}) then
  return 0
end
for i = 1, #ARGV - 1 do
  redis.call('SADD', KEYS[2], ARGV[i])
end
redis.call('PERSIST', KEYS[2])
return 1
"""
        result = await self.redis.eval(
            script,
            2,
            self.status_key(job_id),
            self.source_key(job_id),
            *[str(value) for value in values],
            str(self.settings.archive_job_status_ttl_seconds),
        )
        return bool(result)

    async def _delete_dedupe_if_owned(self, dedupe: str, job_id: str) -> None:
        """仅当去重 key 仍属于指定任务时删除，避免误删新任务的锁。"""
        script = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
        await self.redis.eval(script, 1, dedupe, job_id)

    async def _move_status(self, job_id: str, status: str) -> None:
        """把任务从旧状态索引移动到新状态索引。"""
        raw_score = await self.redis.hget(self.status_key(job_id), "created_ts")
        score = float(raw_score) if raw_score else time.time()
        if status not in ACTIVE_STATUSES:
            score = time.time()
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.zadd(self.index_zset, {job_id: score})
            for candidate in JOB_STATUSES:
                pipe.zrem(self.status_index_key(candidate), job_id)
            pipe.zadd(self.status_index_key(status), {job_id: score})
            await pipe.execute()

    async def _prune_indices(self) -> None:
        """清理超过任务状态保留期的查询索引，避免索引无限增长。"""
        cutoff = time.time() - self.settings.archive_job_status_ttl_seconds
        # Never prune active jobs simply because their creation time is old.
        script = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, 500)
for _, id in ipairs(ids) do
  local status = redis.call('HGET', ARGV[2] .. id, 'status')
  if not status then
    redis.call('ZREM', KEYS[1], id)
    redis.call('ZREM', KEYS[2], id)
  elseif status ~= ARGV[3] then
    redis.call('ZREM', KEYS[1], id)
  end
end
return #ids
"""
        for status in JOB_STATUSES:
            if status not in ACTIVE_STATUSES:
                await self.redis.eval(script, 2, self.status_index_key(status),
                                      self.index_zset, repr(cutoff), self.status_prefix, status)
        if self.work_lookup_enabled:
            await self.redis.eval("""
local expired = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1], 'LIMIT', 0, 1000)
for _, member in ipairs(expired) do
    redis.call('ZREM', KEYS[1], member)
    redis.call('ZREM', KEYS[2], member)
end
return #expired
""", 2, self.work_lookup_key, self.work_lookup_expiry, repr(time.time()))

    async def enqueue(
        self,
        kind: WorkType,
        pixiv_id: int,
        *,
        force_refresh: bool = True,
        bookmark_if_missing: bool = False,
        source_id: int | None = None,
        source_ids: Iterable[int] | None = None,
        display_metadata: dict[str, str] | None = None,
        priority: str = "normal",
        primary_user_id: str | None = None,
        recheck: bool = False,
        recheck_account: tuple[int, str] | None = None,
    ) -> dict[str, Any]:
        """创建归档任务；同一作品已有活动任务时合并来源并返回原任务。"""
        if priority not in {"manual", "normal"}:
            raise ValueError("Unknown archive priority")
        normalized = normalize_job_kind(kind)
        dedupe = self.dedupe_key(normalized, pixiv_id)
        sources = self._source_values(source_id, source_ids)

        job_id = uuid.uuid4().hex
        now = utc_iso()
        created_ts = time.time()
        mapping = {
            "job_id": job_id,
            "status": "queued",
            "priority": priority,
            "kind": normalized.value,
            "pixiv_id": str(pixiv_id),
            "force_refresh": "1" if force_refresh else "0",
            "bookmark_if_missing": "1" if bookmark_if_missing else "0",
            "attempts": "0",
            "created_at": now,
            "created_ts": repr(created_ts),
            "started_at": "",
            "finished_at": "",
            "retry_at": "",
            "error_type": "",
            "error": "",
            "dead_reason": "",
            "result": "",
        }
        if primary_user_id is not None:
            if not str(primary_user_id).isdigit() or int(primary_user_id) <= 0:
                raise ValueError("Invalid pinned primary account")
            mapping.update(primary_only="1", required_account="0", required_user_id=str(primary_user_id))
        if recheck:
            if bookmark_if_missing or not force_refresh or primary_user_id is not None:
                raise ValueError("Resource recheck must refresh without bookmarking")
            mapping["resource_recheck"] = "1"
            if recheck_account is not None:
                lane, uid = recheck_account
                if lane < 0 or not uid.isdigit() or int(uid) <= 0:
                    raise ValueError("Invalid recheck account")
                mapping.update(required_account=str(lane), required_user_id=uid, explicit_recheck_account="1")
                if lane == 0:
                    mapping["primary_only"] = "1"
        elif recheck_account is not None:
            raise ValueError("Account selection requires resource recheck")
        # Optional display-only metadata; not part of identity, scheduling or rate limits.
        for field, limit in (("title", 255), ("author_name", 128), ("author_id", 32)):
            value = (display_metadata or {}).get(field)
            if value:
                mapping["display_" + field] = str(value)[:limit]
        # Publish dedupe ownership, job fields and Stream entry atomically.
        script = """
local sources = cjson.decode(ARGV[6])
local fields = cjson.decode(ARGV[2])
local existing = redis.call('GET', KEYS[1])
if existing then
  local key = ARGV[3] .. existing
  local status = redis.call('HGET', key, 'status')
  local upgrading_bookmark = ARGV[8] == '1' and redis.call('HGET', key, 'bookmark_if_missing') ~= '1'
  local upgrading_refresh = ARGV[7] == '1' and redis.call('HGET', key, 'force_refresh') ~= '1'
  local can_merge = status == 'queued' or status == 'retry_wait' or
    (status == 'running' and not upgrading_bookmark and not upgrading_refresh)
  if fields.resource_recheck then
    local pinned_lane = redis.call('HGET', key, 'required_account')
    local pinned_uid = redis.call('HGET', key, 'required_user_id')
    local active = status == 'queued' or status == 'retry_wait' or status == 'running' or status == 'finalizing'
    local match = not fields.explicit_recheck_account or
      (pinned_lane == fields.required_account and pinned_uid == fields.required_user_id)
    if fields.explicit_recheck_account and fields.required_account ~= '0' and
        redis.call('HGET', key, 'primary_only') == '1' then match = false end
    if active and (not match or not can_merge or redis.call('HGET', key, 'bookmark_if_missing') == '1' or
        (not fields.explicit_recheck_account and redis.call('HGET', key, 'explicit_recheck_account') == '1' and pinned_lane ~= '0') or
        (status == 'running' and redis.call('HGET', key, 'resource_recheck') ~= '1')) then
      return {existing, 2}
    end
  elseif redis.call('HGET', key, 'resource_recheck') == '1' and ARGV[8] == '1' then
    can_merge = false
  elseif redis.call('HGET', key, 'explicit_recheck_account') == '1' and
      redis.call('HGET', key, 'required_account') ~= '0' then
    -- Do not upgrade a strictly auxiliary job with arbitrary/private sources or bookmarks.
    can_merge = false
  end
  if fields.required_user_id and not fields.resource_recheck then
    local pinned_lane = redis.call('HGET', key, 'required_account')
    local pinned_uid = redis.call('HGET', key, 'required_user_id')
    if status == 'running' or (pinned_lane and pinned_lane ~= '' and pinned_lane ~= '0')
        or (pinned_uid and pinned_uid ~= '' and pinned_uid ~= fields.required_user_id) then
      can_merge = false
    end
  end
  if can_merge then
    if fields.resource_recheck then
      redis.call('HSET', key, 'resource_recheck', '1')
      if fields.explicit_recheck_account then
        redis.call('HSET', key, 'explicit_recheck_account', '1')
      end
    elseif fields.required_user_id then
      redis.call('HSET', key, 'primary_only', '1', 'required_account', '0',
                 'required_user_id', fields.required_user_id)
    end
    for _, source in ipairs(sources) do redis.call('SADD', key .. ':sources', tostring(source)) end
    for _, field in ipairs({'display_title', 'display_author_name', 'display_author_id'}) do
      if fields[field] then redis.call('HSETNX', key, field, fields[field]) end
    end
    if ARGV[7] == '1' then redis.call('HSET', key, 'force_refresh', '1') end
    if ARGV[8] == '1' then redis.call('HSET', key, 'bookmark_if_missing', '1') end
    redis.call('PERSIST', key)
    redis.call('PERSIST', key .. ':sources')
    redis.call('PERSIST', KEYS[1])
    redis.call('ZADD', KEYS[7], 0, fields.pixiv_id .. ':' .. fields.kind .. ':' .. existing)
    return {existing, 1}
  end
end
for name, value in pairs(fields) do redis.call('HSET', KEYS[2], name, value) end
for _, source in ipairs(sources) do redis.call('SADD', KEYS[3], tostring(source)) end
redis.call('SET', KEYS[1], ARGV[1])
redis.call('ZADD', KEYS[4], ARGV[9], ARGV[1])
redis.call('ZADD', KEYS[5], ARGV[9], ARGV[1])
redis.call('XADD', KEYS[6], '*', 'job_id', ARGV[1])
redis.call('ZADD', KEYS[7], 0, fields.pixiv_id .. ':' .. fields.kind .. ':' .. ARGV[1])
return {ARGV[1], 0}
"""
        accepted_id, deduplicated = await self.redis.eval(
            script, 7, dedupe, self.status_key(job_id), self.source_key(job_id),
            self.index_zset, self.status_index_key("queued"),
            self.priority_stream if priority == "manual" else self.stream,
            self.work_lookup_key, job_id, json.dumps(mapping), self.status_prefix,
            str(self.settings.archive_job_status_ttl_seconds),
            str(self.settings.archive_job_dedupe_ttl_seconds), json.dumps(sources),
            mapping["force_refresh"], mapping["bookmark_if_missing"], repr(created_ts),
        )
        # An uncertain response may follow a successful publication. Never
        # delete its status/Stream entry or a newer submitter's dedupe key.
        value = await self.get(accepted_id)
        if value is None:
            raise RuntimeError("Published archive job status is missing")
        value["deduplicated"] = int(deduplicated) == 1
        if int(deduplicated) == 2:
            value["route_conflict"] = True
        return value

    async def get(self, job_id: str) -> dict[str, Any] | None:
        """读取单个归档任务及其来源 ID。"""
        raw = await self.redis.hgetall(self.status_key(job_id))
        if not raw:
            return None
        value = self._decode(raw)
        values = await self.redis.smembers(self.source_key(job_id))
        value["source_ids"] = sorted(int(item) for item in values)
        return value

    async def search_jobs(self, lookup: str, *, status: str | None = None,
                          page: int = 1, page_size: int = 50) -> dict:
        """Exact ID search. Never perform a full queue scan per HTTP request."""
        lookup = lookup.strip().lower()
        if status is not None and status not in JOB_STATUSES:
            raise ValueError("Unknown archive job status")
        ready = True
        limited = False
        members = []
        if re.fullmatch(r"[0-9a-f]{32}", lookup):
            ids = [lookup]
        elif re.fullmatch(r"[1-9][0-9]{0,19}", lookup):
            prefix = lookup + ":"
            # All scores are zero; lexicographic range is an exact ID prefix.
            members = await self.redis.zrangebylex(self.work_lookup_key,
                "[" + prefix, "[" + prefix + "~", start=0, num=1001)
            limited = len(members) > 1000
            members = members[:1000]
            ids = [member.rsplit(":", 1)[1] for member in members]
            ready = bool(await self.redis.exists(self.work_lookup_ready))
            # The active dedupe owner remains discoverable even while the
            # batched legacy lookup migration is still running.
            owners = await self.redis.mget([self.dedupe_key(kind, int(lookup))
                for kind in (WorkType.NOVEL, WorkType.ILLUST)])
            ids.extend(owner for owner in owners if owner)
        else:
            raise ValueError("Enter a numeric Pixiv ID or 32-character job ID")
        ids = list(dict.fromkeys(ids))
        rows = []
        missing = set()
        for start in range(0, len(ids), 200):
            batch = ids[start:start + 200]
            async with self.redis.pipeline(transaction=False) as pipe:
                for jid in batch:
                    pipe.hgetall(self.status_key(jid))
                    pipe.smembers(self.source_key(jid))
                raw = await pipe.execute()
            for jid, job, sources in zip(batch, raw[::2], raw[1::2]):
                if not job:
                    missing.add(jid)
                    continue
                value = self._decode(job)
                value["source_ids"] = sorted(int(item) for item in sources)
                if (not status or value["status"] == status) and (len(lookup) == 32 or str(value["pixiv_id"]) == lookup):
                    rows.append(value)
        stale = [member for member in members if member.rsplit(":", 1)[1] in missing]
        if stale:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.zrem(self.work_lookup_key, *stale)
                pipe.zrem(self.work_lookup_expiry, *stale)
                await pipe.execute()
        rows.sort(key=lambda row: (row.get("created_ts", 0), row["job_id"]), reverse=True)
        total = len(rows)
        start = (page - 1) * page_size
        return {"items": rows[start:start + page_size], "search_index_ready": ready,
                "search_limited": limited, "pagination": {"page": page, "page_size": page_size,
                "total": total, "pages": math.ceil(total / page_size)}}

    async def list_jobs(
        self,
        *,
        status: str | None = None,
        page: int = 1,
        page_size: int = 50,
        lookup: str | None = None,
    ) -> dict[str, Any]:
        """按创建时间倒序分页查询归档任务，可按状态过滤。"""
        if lookup is not None:
            return await self.search_jobs(lookup, status=status, page=page, page_size=page_size)
        if status is not None and status not in JOB_STATUSES:
            raise ValueError(f"不支持的归档任务状态: {status}")
        await self._prune_indices()
        index = self.status_index_key(status) if status else self.index_zset
        total = int(await self.redis.zcard(index))
        start = (page - 1) * page_size
        job_ids = await self.redis.zrevrange(index, start, start + page_size - 1)
        items = []
        stale = []
        async with self.redis.pipeline(transaction=False) as pipe:
            for job_id in job_ids:
                pipe.hgetall(self.status_key(job_id))
                pipe.smembers(self.source_key(job_id))
            raw = await pipe.execute()
        for job_id, job, sources in zip(job_ids, raw[::2], raw[1::2]):
            if not job:
                stale.append(job_id)
                continue
            value = self._decode(job)
            value["source_ids"] = sorted(int(item) for item in sources)
            items.append(value)
        if stale:
            async with self.redis.pipeline(transaction=True) as pipe:
                for job_id in stale:
                    pipe.zrem(index, job_id)
                await pipe.execute()
            total = max(0, total - len(stale))
        return {
            "items": items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "pages": math.ceil(total / page_size) if total else 0,
            },
        }

    async def replay(self, job_id: str) -> dict[str, Any] | None:
        """把终态任务重新创建为新任务，并保留原任务来源信息。"""
        previous = await self.get(job_id)
        if not previous:
            return None
        if previous["status"] in ACTIVE_STATUSES:
            previous["deduplicated"] = True
            return previous
        return await self.enqueue(
            WorkType(previous["kind"]),
            int(previous["pixiv_id"]),
            force_refresh=bool(previous["force_refresh"]),
            bookmark_if_missing=bool(previous.get("bookmark_if_missing")),
            source_ids=previous.get("source_ids") or [],
            display_metadata={field: previous.get("display_" + field, "") for field in ("title", "author_id", "author_name")},
            priority=previous.get("priority") or "normal",
            primary_user_id=(previous.get("required_user_id") if str(previous.get("required_account")) == "0"
                             and previous.get("resource_recheck") != "1" else None),
            recheck=previous.get("resource_recheck") == "1",
            recheck_account=(int(previous["required_account"]), previous["required_user_id"])
            if previous.get("explicit_recheck_account") == "1" and previous.get("required_user_id") else None,
        )

    async def retry(self, job_id: str) -> dict[str, Any] | None:
        """兼容旧接口：手动 retry 等价于 replay。"""
        return await self.replay(job_id)

    async def mark_running(
        self,
        job_id: str,
        consumer: str,
    ) -> dict[str, Any] | None:
        """认领 queued/running/finalizing 任务并增加尝试次数。

        对 retry_wait、dead、succeeded 等状态返回 None，worker 会清理对应的
        旧 Stream 消息而不会重复执行。
        """
        key = self.status_key(job_id)
        script = """
local status = redis.call('HGET', KEYS[1], 'status')
if status ~= 'queued' and status ~= 'running' and status ~= 'finalizing' then return 0 end
redis.call('HINCRBY', KEYS[1], 'attempts', 1)
redis.call('HSET', KEYS[1], 'status', 'running', 'started_at', ARGV[1],
  'finished_at', '', 'retry_at', '', 'consumer', ARGV[2], 'error_type', '', 'error', '', 'dead_reason', '')
redis.call('PERSIST', KEYS[1])
redis.call('PERSIST', KEYS[2])
return 1
"""
        claimed = await self.redis.eval(
            script, 2, key, self.source_key(job_id), utc_iso(), consumer,
            str(self.settings.archive_job_status_ttl_seconds),
        )
        if not claimed:
            return None
        await self._move_status(job_id, "running")
        return await self.get(job_id)

    async def mark_finalizing(self, job_id: str) -> dict[str, Any] | None:
        """进入来源关系最终落库阶段，禁止新来源继续并入当前任务。"""
        key = self.status_key(job_id)
        script = """
if redis.call('HGET', KEYS[1], 'status') ~= 'running' then return 0 end
redis.call('HSET', KEYS[1], 'status', 'finalizing')
return 1
"""
        if not await self.redis.eval(script, 1, key):
            return None
        await self._move_status(job_id, "finalizing")
        return await self.get(job_id)

    def retry_delay_seconds(self, attempts: int) -> int:
        """根据已执行次数计算指数退避时间。"""
        exponent = max(0, int(attempts) - 1)
        delay = self.settings.archive_job_retry_base_seconds * (2 ** exponent)
        return min(delay, self.settings.archive_job_retry_max_seconds)

    async def schedule_retry(
        self,
        stream_id: str,
        job_id: str,
        exc: Exception,
        *,
        delay_seconds: int,
        primary_only: bool = False,
        refund_attempt: bool = False,
        required_account: int | None = None,
        required_user_id: str | None = None,
    ) -> None:
        """把失败任务放入延迟重试集合，并原子 ACK 当前 Stream 消息。"""
        retry_epoch = time.time() + max(1, int(delay_seconds))
        retry_at = datetime.fromtimestamp(retry_epoch, timezone.utc).isoformat()
        job = await self.get(job_id)
        if job is None:
            await self.ack(stream_id)
            return
        dedupe = self.dedupe_key(
            WorkType(job["kind"]),
            int(job["pixiv_id"]),
        )
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                self.status_key(job_id),
                mapping={
                    "status": "retry_wait",
                    "retry_at": retry_at,
                    "error_type": exc.__class__.__name__,
                    "error": redact(str(exc))[:1000],
                    "finished_at": "",
                    "dead_reason": "",
                },
            )
            pipe.persist(self.status_key(job_id))
            pipe.persist(self.source_key(job_id))
            if primary_only:
                pipe.hset(self.status_key(job_id), 'primary_only', '1')
                pipe.hdel(self.status_key(job_id), 'required_account', 'required_user_id')
            if required_account is not None:
                pipe.hset(self.status_key(job_id), 'required_account', str(required_account))
                pipe.hset(self.status_key(job_id), 'required_user_id', required_user_id or '')
            if (primary_only or refund_attempt) and int(job.get('attempts', 0)) > 0:
                pipe.hincrby(self.status_key(job_id), 'attempts', -1)
            pipe.persist(dedupe)
            pipe.zadd(self.retry_zset, {job_id: retry_epoch})
            stream, message_id = self._stream_ref(stream_id)
            pipe.xack(stream, self.group, message_id)
            pipe.xdel(stream, message_id)
            await pipe.execute()
        await self._move_status(job_id, "retry_wait")

    async def promote_due_retries(self, limit: int = 50) -> int:
        """把到期的 retry_wait 任务重新投递到主 Stream。

        Lua 保证同一重试任务在多 worker 场景下只会被一个实例重新投递。
        """
        now = time.time()
        job_ids = await self.redis.zrangebyscore(
            self.retry_zset,
            "-inf",
            now,
            start=0,
            num=max(1, int(limit)),
        )
        promoted = 0
        script = """
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not score or tonumber(score) > tonumber(ARGV[2]) then
  return 0
end
local status = redis.call('HGET', KEYS[2], 'status')
if status ~= 'retry_wait' then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 0
end
if redis.call('ZREM', KEYS[1], ARGV[1]) == 0 then
  return 0
end
redis.call('HSET', KEYS[2], 'status', 'queued', 'retry_at', '')
local stream = KEYS[3]
if redis.call('HGET', KEYS[2], 'priority') == 'manual' then stream = KEYS[4] end
redis.call('XADD', stream, '*', 'job_id', ARGV[1])
return 1
"""
        for job_id in job_ids:
            result = await self.redis.eval(
                script,
                4,
                self.retry_zset,
                self.status_key(job_id),
                self.stream,
                self.priority_stream,
                job_id,
                repr(now),
            )
            if result:
                promoted += 1
                await self._move_status(job_id, "queued")
        return promoted

    async def mark_succeeded(self, job_id: str, result: dict[str, Any]) -> None:
        """Record success only after durable storage and source writes."""
        if self.work_lookup_enabled:
            job = await self.get(job_id)
            if not job:
                raise RuntimeError("Cannot finalize missing archive job")
            member = self.lookup_member(job["kind"], job["pixiv_id"], job_id)
            script = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then return 0 end
if status == 'dead' or status == 'failed' or status == 'retry_wait' then return 0 end
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2])/1000000
redis.call('HSET', KEYS[1], 'status', 'succeeded', 'finished_at', ARGV[2],
 'retry_at', '', 'result', ARGV[3], 'error_type', '', 'error', '', 'dead_reason', '')
if redis.call('GET', KEYS[3]) == ARGV[1] then redis.call('DEL', KEYS[3]) end
redis.call('ZREM', KEYS[4], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[4])
redis.call('EXPIRE', KEYS[2], ARGV[4])
redis.call('ZADD', KEYS[5], now, ARGV[1])
redis.call('ZADD', KEYS[6], 0, ARGV[5])
redis.call('ZADD', KEYS[7], now + tonumber(ARGV[4]), ARGV[5])
for i=8,#KEYS do redis.call('ZREM', KEYS[i], ARGV[1]) end
redis.call('ZADD', KEYS[8], now, ARGV[1])
return 1
"""
            keys = [self.status_key(job_id), self.source_key(job_id),
                self.dedupe_key(WorkType(job["kind"]), int(job["pixiv_id"])),
                self.retry_zset, self.index_zset, self.work_lookup_key, self.work_lookup_expiry,
                self.status_index_key("succeeded"),
                *[self.status_index_key(s) for s in JOB_STATUSES if s != "succeeded"]]
            saved = await self.redis.eval(script, len(keys), *keys, job_id, utc_iso(),
                json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                self.settings.archive_job_status_ttl_seconds, member)
            if not saved:
                raise RuntimeError("Archive job no longer eligible for success")
            return
        await self.redis.hset(
            self.status_key(job_id),
            mapping={
                "status": "succeeded",
                "finished_at": utc_iso(),
                "retry_at": "",
                "result": json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                "error_type": "",
                "error": "",
                "dead_reason": "",
            },
        )
        await self._finish(job_id, status="succeeded")

    async def mark_dead(
        self,
        job_id: str,
        exc: Exception,
        *,
        reason: str,
    ) -> None:
        """把不可恢复或重试耗尽的任务写入 dead 状态和 DLQ Stream。"""
        job = await self.get(job_id)
        if job is None:
            return
        finished = utc_iso()
        error_text = redact(str(exc))[:1000]
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                self.status_key(job_id),
                mapping={
                    "status": "dead",
                    "finished_at": finished,
                    "retry_at": "",
                    "error_type": exc.__class__.__name__,
                    "error": error_text,
                    "dead_reason": reason,
                    "result": "",
                },
            )
            pipe.zrem(self.retry_zset, job_id)
            pipe.xadd(
                self.dead_stream,
                {
                    "job_id": job_id,
                    "kind": str(job["kind"]),
                    "pixiv_id": str(job["pixiv_id"]),
                    "attempts": str(job["attempts"]),
                    "reason": reason,
                    "execution_account": str(job.get("execution_account") or "primary"),
                    "error_type": exc.__class__.__name__,
                    "error": error_text,
                    "dead_at": finished,
                },
                maxlen=self.settings.archive_job_dead_maxlen,
                approximate=True,
            )
            await pipe.execute()
        await self._finish(job_id, status="dead")

    async def mark_failed(self, job_id: str, exc: Exception) -> None:
        """兼容旧调用：失败任务直接记为 failed，不写入 DLQ。"""
        await self.redis.hset(
            self.status_key(job_id),
            mapping={
                "status": "failed",
                "finished_at": utc_iso(),
                "retry_at": "",
                "error_type": exc.__class__.__name__,
                "error": redact(str(exc))[:1000],
                "dead_reason": "",
                "result": "",
            },
        )
        await self._finish(job_id, status="failed")

    async def _finish(self, job_id: str, *, status: str) -> None:
        """结束任务、释放去重 key，并刷新任务状态的保留时间。"""
        job = await self.get(job_id)
        if job:
            dedupe = self.dedupe_key(
                WorkType(job["kind"]),
                int(job["pixiv_id"]),
            )
            await self._delete_dedupe_if_owned(dedupe, job_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.zrem(self.retry_zset, job_id)
            pipe.expire(
                self.status_key(job_id),
                self.settings.archive_job_status_ttl_seconds,
            )
            pipe.expire(
                self.source_key(job_id),
                self.settings.archive_job_status_ttl_seconds,
            )
            if job and self.work_lookup_enabled:
                member = self.lookup_member(job["kind"], job["pixiv_id"], job_id)
                pipe.zadd(self.work_lookup_key, {member: 0})
                pipe.zadd(self.work_lookup_expiry, {
                    member: time.time() + self.settings.archive_job_status_ttl_seconds})
            await pipe.execute()
        await self._move_status(job_id, status)

    async def backpressure(self) -> dict:
        """Hysteresis based on durable stream messages and delayed retries."""
        high = self.settings.archive_queue_high_watermark
        low = min(self.settings.archive_queue_low_watermark, max(0, high - 1))
        key = self.stream + ":backpressure"
        if high == 0:
            return {"paused": False, "backlog": int(await self.redis.xlen(self.stream)) + int(await self.redis.xlen(self.priority_stream)) + int(await self.redis.zcard(self.retry_zset)), "high": 0, "low": 0}
        script = """
local count = redis.call('XLEN', KEYS[1]) + redis.call('ZCARD', KEYS[2]) + redis.call('XLEN', KEYS[4])
local paused = redis.call('GET', KEYS[3]) == '1'
if count >= tonumber(ARGV[1]) then paused = true
elseif count <= tonumber(ARGV[2]) then paused = false end
if paused then redis.call('SET', KEYS[3], '1') else redis.call('DEL', KEYS[3]) end
return {count, paused and 1 or 0}
"""
        count, paused = await self.redis.eval(script, 4, self.stream, self.retry_zset, key, self.priority_stream, high, low)
        return {"paused": bool(paused), "backlog": int(count), "high": high, "low": low}

    async def protect_legacy_active(self) -> int:
        """Upgrade existing active hashes without overwriting a newer dedupe owner."""
        script = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status then return 0 end
redis.call('ZADD', KEYS[4], 0, ARGV[2])
if status ~= 'queued' and status ~= 'running' and status ~= 'finalizing' and status ~= 'retry_wait' then
    local ttl = redis.call('PTTL', KEYS[1])
    if ttl == -1 then
        -- Repair an interrupted terminal bookkeeping step, without replaying it.
        redis.call('EXPIRE', KEYS[1], ARGV[3])
        redis.call('EXPIRE', KEYS[2], ARGV[3])
        ttl = tonumber(ARGV[3]) * 1000
    end
    if ttl > 0 then
        local t = redis.call('TIME')
        redis.call('ZADD', KEYS[5], tonumber(t[1]) + tonumber(t[2])/1000000 + ttl/1000, ARGV[2])
    end
    if redis.call('GET', KEYS[3]) == ARGV[1] then redis.call('DEL', KEYS[3]) end
    return 0
end
redis.call('ZREM', KEYS[5], ARGV[2])
redis.call('PERSIST', KEYS[1])
redis.call('PERSIST', KEYS[2])
local owner = redis.call('GET', KEYS[3])
if owner == ARGV[1] then redis.call('PERSIST', KEYS[3])
elseif not owner and status ~= 'finalizing' then redis.call('SET', KEYS[3], ARGV[1], 'NX') end
return 1
"""
        protected = scanned = cursor = 0
        started = last_report = time.monotonic()
        logger.info("archive_queue_protection_started")
        while True:
            cursor, keys = await self.redis.scan(cursor=cursor, match=self.status_prefix + "*", count=500)
            # SCAN COUNT is a hint. Limit pipeline size even if Redis returns
            # more keys, and fetch only routing metadata, never work results.
            valid = [(key, key[len(self.status_prefix):]) for key in keys]
            valid = [(key, jid) for key, jid in valid if len(jid) == 32
                     and all(c in "0123456789abcdef" for c in jid)]
            for offset in range(0, len(valid), 500):
                batch = valid[offset:offset + 500]
                async with self.redis.pipeline(transaction=False) as pipe:
                    for key, _ in batch:
                        pipe.hmget(key, "status", "kind", "pixiv_id")
                    rows = await pipe.execute()
                async with self.redis.pipeline(transaction=False) as pipe:
                    for (key, jid), (status, kind, wid) in zip(batch, rows):
                        if status in JOB_STATUSES and kind in {"novel", "illust", "manga", "ugoira"} and str(wid).isdigit():
                            pipe.eval(script, 5, key, self.source_key(jid),
                                      self.dedupe_key(WorkType(kind), int(wid)),
                                      self.work_lookup_key, self.work_lookup_expiry, jid,
                                      self.lookup_member(kind, wid, jid), self.settings.archive_job_status_ttl_seconds)
                    protected += sum(int(result) for result in await pipe.execute())
                scanned += len(batch)
            now = time.monotonic()
            if now - last_report >= 5:
                logger.info("archive_queue_protection_progress", extra={
                    "count": scanned, "queued": protected, "duration_ms": round((now-started)*1000, 2)})
                last_report = now
            if not cursor:
                break
        await self.redis.set(self.work_lookup_ready, "1")
        logger.info("archive_queue_protection_completed", extra={
            "count": scanned, "queued": protected, "duration_ms": round((time.monotonic()-started)*1000, 2)})
        return protected

    def account_metrics_key(self, account: str, day: str | None = None) -> str:
        day = day or datetime.now(timezone.utc).date().isoformat()
        return self.status_prefix + "metrics:" + day + ":" + account

    async def record_account_event(self, account: str, outcome: str, duration_ms: int) -> None:
        """Bounded daily attempt counters; never store credentials or remote payloads."""
        key = self.account_metrics_key(account)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hincrby(key, outcome, 1)
            pipe.hincrby(key, "duration_ms", max(0, duration_ms))
            pipe.expire(key, 8 * 86400)
            await pipe.execute()

    @staticmethod
    def recoverable_local_failure(job: dict) -> bool:
        if job.get("status") != "dead" or job.get("recovered_to"):
            return False
        error = str(job.get("error") or "")
        typ = job.get("error_type")
        if typ == "IntegrityError" and "1062" in error:
            return any(key in error for key in ("tags.uk_tag_name", "uk_tag_name", "uk_sync_source_identity"))
        if typ == "OperationalError":
            return any(f"({errno}," in error for errno in (1205, 1213))
        return False

    async def recover_local_failures(self, *, limit: int = 50, dry_run: bool = True, cursor: int = 0) -> dict:
        """Review a bounded page; explicit replay only for known local DB contention."""
        next_cursor, entries = await self.redis.zscan(self.status_index_key("dead"), cursor=cursor, count=100)
        candidates = []
        for job_id, _ in entries:
            job = await self.get(job_id)
            if job and self.recoverable_local_failure(job):
                candidates.append(job)
        # Redis SCAN count is a hint, not a strict bound. Return all candidate
        # IDs from this page so operators can repeat without losing a match.
        if dry_run:
            return {"matches": len(candidates), "jobs": [{"job_id": j["job_id"], "pixiv_id": str(j["pixiv_id"]),
                "kind": j["kind"], "error_type": j["error_type"]} for j in candidates[:limit]],
                "next_cursor": str(next_cursor), "dry_run": True}
        replayed = []
        for job in candidates[:limit]:
            # An old DLQ record can outlive a later successful archive. Replay
            # still passes through the regular work lock and source dedupe.
            marker = self.status_key(job["job_id"]) + ":local_recovery"
            # Lease avoids concurrent operator clicks. Keep the result on the
            # original terminal hash so later batch scans don't replay it again.
            if not await self.redis.set(marker, "1", nx=True, ex=300):
                continue
            try:
                current = await self.get(job["job_id"])
                if not current or not self.recoverable_local_failure(current):
                    continue
                result = await self.replay(job["job_id"])
                if result:
                    await self.redis.hset(self.status_key(job["job_id"]), "recovered_to", result["job_id"])
                    replayed.append(result["job_id"])
            finally:
                await self.redis.delete(marker)
        return {"matches": len(candidates), "replayed": len(replayed), "job_ids": replayed,
                "next_cursor": str(next_cursor), "dry_run": False}

    async def queue_stats(self) -> dict[str, Any]:
        """返回归档队列、重试集合、DLQ 和各任务状态的统计信息。"""
        await self.ensure_group()
        await self._prune_indices()
        pending = 0
        for stream in (self.stream, self.priority_stream):
            pending_info = await self.redis.xpending(stream, self.group)
            if isinstance(pending_info, dict):
                pending += int(pending_info.get("pending", 0))
            else:
                try:
                    pending += int(pending_info[0])
                except (TypeError, IndexError, ValueError):
                    pass
        status_counts = {
            status: int(await self.redis.zcard(self.status_index_key(status)))
            for status in JOB_STATUSES
        }
        return {
            "stream_length": int(await self.redis.xlen(self.stream)) + int(await self.redis.xlen(self.priority_stream)),
            "priority_length": int(await self.redis.xlen(self.priority_stream)),
            "pending": pending,
            "retry_wait": int(await self.redis.zcard(self.retry_zset)),
            "dead_letter_events": int(await self.redis.xlen(self.dead_stream)),
            "status_counts": status_counts,
        }

    async def read_one(self, consumer: str, *, block_ms: int = 5000) -> tuple[str, str] | None:
        """Prefer manual work, but service one normal job after three urgent jobs."""
        await self.ensure_group()
        order = (self.stream, self.priority_stream) if self._priority_streak >= 3 else (self.priority_stream, self.stream)
        for stream in order:
            item = await self._read_lane(stream, consumer)
            if item:
                self._priority_streak = min(3, self._priority_streak + 1) if stream == self.priority_stream else 0
                return item
        # Keep the wait bounded so new urgent work is noticed promptly. Reading
        # multiple streams at once could return multiple pending entries.
        item = await self._read_lane(self.stream, consumer, block=min(1000, max(1, block_ms)))
        if item:
            self._priority_streak = 0
        return item

    async def _read_lane(self, stream: str, consumer: str, *, block=None):
        pending = await self.redis.xpending_range(stream, self.group, min="-", max="+",
            count=1, idle=self.settings.archive_job_claim_idle_ms)
        messages = []
        if pending:
            messages = await self.redis.xclaim(stream, self.group, consumer,
                min_idle_time=self.settings.archive_job_claim_idle_ms,
                message_ids=[pending[0]["message_id"]])
        if not messages:
            rows = await self.redis.xreadgroup(self.group, consumer,
                streams={stream: ">"}, count=1, block=block)
            messages = rows[0][1] if rows else []
        if not messages:
            return None
        message_id, fields = messages[0]
        job_id = fields.get("job_id")
        ref = ("priority/" + message_id) if stream == self.priority_stream else message_id
        if not job_id:
            await self.ack(ref)
            return None
        return ref, job_id

    async def touch(self, stream_id: str, consumer: str) -> None:
        stream, message_id = self._stream_ref(stream_id)
        await self.redis.xclaim(stream, self.group, consumer, min_idle_time=0,
            message_ids=[message_id], justid=True)

    async def ack(self, stream_id: str) -> None:
        stream, message_id = self._stream_ref(stream_id)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xack(stream, self.group, message_id)
            pipe.xdel(stream, message_id)
            await pipe.execute()

    @staticmethod
    def _decode(raw: dict[str, Any]) -> dict[str, Any]:
        """把 Redis 字符串字段恢复为 API 友好的 Python 类型。"""
        value = dict(raw)
        for key in ("pixiv_id", "attempts"):
            if key in value and value[key] != "":
                value[key] = int(value[key])
        if value.get("created_ts"):
            value["created_ts"] = float(value["created_ts"])
        for flag in ("force_refresh", "bookmark_if_missing"):
            value[flag] = value.get(flag, False) in (
                True,
                1,
                "1",
                "true",
                "True",
            )
        result = value.get("result")
        if result:
            try:
                value["result"] = json.loads(result)
            except (TypeError, ValueError):
                pass
        value.pop("consumer", None)
        value.setdefault("deduplicated", False)
        value.setdefault("priority", "normal")
        return value
