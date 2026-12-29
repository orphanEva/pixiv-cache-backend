"""One dispatcher, one pending lease owner, one in-flight job per account."""
from __future__ import annotations

import asyncio
import logging
from sqlalchemy import select

from app.clients.account_client_pool import new_client
from app.core.errors import PixivAuthError, PixivAuthenticationUnavailableError
from app.core.maintenance import maintenance_active
from app.db.session import SessionLocal
from app.models.work import PixivWork, SyncSource, SyncSourceType, SyncRestrict, work_identity

logger = logging.getLogger(__name__)


class LaneBusy(Exception):
    """Local routing delay, not a remote error or a work attempt."""


def public_sources(sources, expected_ids):
    allowed = {SyncSourceType.AUTHOR, SyncSourceType.NOVEL_SERIES, SyncSourceType.MANGA_SERIES}
    return (bool(expected_ids) and {s.id for s in sources} == set(expected_ids)
            and all(s.source_type in allowed and s.restrict_mode == SyncRestrict.PUBLIC
                    and str(s.remote_user_id).isdigit() and s.account_id is None for s in sources))


async def eligible(job):
    if not job or job.get('bookmark_if_missing') or job.get('primary_only') == '1':
        return False
    ids = job.get('source_ids') or []
    if not ids:
        return False
    async with SessionLocal() as session:
        if await session.get(PixivWork, work_identity(job['kind'],job['pixiv_id'])) is not None:
            return False
        sources = (await session.execute(select(SyncSource).where(SyncSource.id.in_(ids)))).scalars().all()
        return public_sources(sources, ids)


def heartbeat_key(settings, index):
    return f"{settings.archive_worker_heartbeat_key}:account:{index}"


class AccountDispatcher:
    def __init__(self, worker, profiles):
        self.worker = worker
        self.profiles = profiles
        self.clients = {0: worker.client}
        self.clients.update({p.index:new_client(p,worker.redis) for p in profiles if p.enabled})
        self.states = {p.index: ('starting' if p.enabled else 'disabled') for p in profiles}
        self.states[0] = 'starting'
        self.tasks = {}
        self.last = -1

    async def publish(self):
        async with self.worker.redis.pipeline(transaction=True) as pipe:
            for i,state in self.states.items():
                pipe.set(heartbeat_key(self.worker.settings,i),state,ex=self.worker.settings.archive_worker_heartbeat_ttl_seconds)
            await pipe.execute()

    async def heartbeat(self):
        while not self.worker.stop_event.is_set():
            await self.publish()
            await asyncio.sleep(max(2,self.worker.settings.archive_worker_heartbeat_ttl_seconds//3))

    async def initialize(self):
        # Each lane verifies its own identity; a broken main credential must not
        # mark unrelated authorized auxiliary accounts as failed.
        async def probe(i, client):
            while not self.worker.stop_event.is_set():
                if self.states[i] in {'starting', 'auth_cooldown'} and i not in self.tasks:
                    try:
                        if await client.worker_auth_ready():
                            profile = next((p for p in self.profiles if p.index == i), None)
                            expected = profile.user_id if profile else self.worker.settings.pixiv_primary_user_id.strip()
                            identity = await client.get_account_identity(force=True) if profile and profile.cookie else {
                                'app_user_id': await client.get_authenticated_user_id(),
                            }
                            if str(identity.get('app_user_id')) != expected or (
                                profile and profile.cookie and str(identity.get('web_user_id')) != expected
                            ):
                                raise PixivAuthError('Configured account identity mismatch')
                            self.states[i] = 'ready'
                        else:
                            self.states[i] = 'auth_cooldown'
                    except PixivAuthError as exc:
                        self.states[i] = 'auth_failed'
                        logger.warning('archive_account_auth_failed', extra={
                            'execution_account': f'account-{i}', 'error_type': type(exc).__name__})
                    except Exception as exc:
                        self.states[i] = 'auth_cooldown'
                        await client.rate_limiter.mark_auth_failure()
                        logger.warning('archive_account_probe_failed', extra={
                            'execution_account': f'account-{i}', 'error_type': type(exc).__name__})
                try:
                    await asyncio.wait_for(self.worker.stop_event.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass
        await asyncio.gather(*(probe(i, client) for i, client in self.clients.items()))

    def reap(self):
        for i,task in list(self.tasks.items()):
            if task.done():
                del self.tasks[i]
                task.result()

    async def refresh_auth_gates(self):
        # A sibling API/sync process may have recorded a primary auth failure.
        # Check ready lanes without blocking on a remote authentication probe.
        for i, client in self.clients.items():
            if self.states[i] == 'ready' and i not in self.tasks:
                if await client.rate_limiter.auth_retry_after() > 0:
                    self.states[i] = 'auth_cooldown'

    def available(self, shared, required_account=None):
        candidates = [i for i,s in self.states.items() if s=='ready' and i not in self.tasks
                      and (shared or i==0) and (required_account is None or i == required_account)]
        if not candidates:
            return None
        return next((i for i in candidates if i>self.last),candidates[0])

    async def execute(self, i, stream_id, job_id):
        self.states[i] = 'busy'
        try:
            auth_failed = await self.worker._process(stream_id, job_id, account_index=i, client=self.clients[i])
            self.states[i] = 'auth_cooldown' if auth_failed else 'ready'
        finally:
            if self.states[i]=='busy':
                self.states[i]='ready'

    async def run(self):
        init = asyncio.create_task(self.initialize())
        beat = asyncio.create_task(self.heartbeat())
        pending_lease = None
        try:
            while not self.worker.stop_event.is_set():
                self.reap()
                if beat.done():
                    beat.result()
                if init.done():
                    init.result()
                from app.storage.local_storage import LocalStorage
                if (await asyncio.to_thread(LocalStorage().space_status))["paused"]:
                    await asyncio.sleep(10)
                    continue
                if await maintenance_active(self.worker.redis):
                    await asyncio.sleep(2)
                    continue
                if not await self.worker.circuit.wait_for_consumer(self.worker.stop_event):
                    break
                await self.refresh_auth_gates()
                if self.available(True) is None:
                    await asyncio.sleep(.2)
                    continue
                await self.worker.queue.promote_due_retries()
                item = await self.worker.queue.read_one(self.worker.consumer,block_ms=self.worker.settings.archive_worker_block_ms)
                if not item:
                    continue
                stream_id,job_id = item
                # Keep a reserved message alive while awaiting the eligible lane.
                pending_lease = asyncio.create_task(self.worker._touch_job_lease(stream_id))
                job = await self.worker.queue.get(job_id)
                if not job or job.get('status') not in {'queued', 'running', 'finalizing'}:
                    await self.worker.queue.ack(stream_id)
                    pending_lease.cancel()
                    await asyncio.gather(pending_lease, return_exceptions=True)
                    pending_lease = None
                    continue
                shared = await eligible(job)
                pinned = job.get('required_account')
                required_account = int(pinned) if pinned not in (None, '') else None
                pinned_user = job.get('required_user_id')
                if (job.get('explicit_recheck_account') == '1' and required_account not in (None, 0)
                        and not shared):
                    from app.core.errors import PrimaryArchiveRequired
                    await self.worker.queue.mark_dead(job_id, PrimaryArchiveRequired('Selected auxiliary account is no longer eligible'),
                                                      reason='account_ineligible')
                    await self.worker.queue.ack(stream_id)
                    pending_lease.cancel()
                    await asyncio.gather(pending_lease, return_exceptions=True)
                    pending_lease = None
                    continue
                if pinned_user and (required_account not in self.clients or
                        getattr(self.clients[required_account], 'expected_user_id', None) != pinned_user):
                    required_account = -1  # never redirect a pinned job to a replacement account
                while not self.worker.stop_event.is_set():
                    self.reap()
                    if pending_lease.done():
                        pending_lease.result()
                    if beat.done():
                        beat.result()
                    if not await self.worker.circuit.wait_for_consumer(self.worker.stop_event):
                        break
                    if init.done():
                        init.result()
                    await self.refresh_auth_gates()
                    i = self.available(shared, required_account)
                    if i is not None:
                        self.last=i
                        self.tasks[i]=asyncio.create_task(self.execute(i,stream_id,job_id))
                        break
                    candidates = [lane for lane in self.states
                                  if (shared or lane == 0) and (required_account is None or lane == required_account)]
                    if not candidates or all(self.states[lane] in {'auth_failed', 'auth_cooldown', 'starting', 'disabled'}
                                             for lane in candidates):
                        # No authorized lane is currently usable. Return this job
                        # to the delay queue without consuming a work attempt.
                        await self.worker.queue.schedule_retry(
                            stream_id, job_id, PixivAuthenticationUnavailableError('Assigned account unavailable'),
                            delay_seconds=60)
                        break
                    if self.available(True) is not None:
                        await self.worker.queue.schedule_retry(
                            stream_id, job_id, LaneBusy("Eligible account is busy"),
                            delay_seconds=5)
                        break
                    await asyncio.sleep(.2)
                pending_lease.cancel()
                await asyncio.gather(pending_lease,return_exceptions=True)
                pending_lease=None
        finally:
            if pending_lease:
                pending_lease.cancel()
                await asyncio.gather(pending_lease,return_exceptions=True)
            init.cancel()
            await asyncio.gather(init,return_exceptions=True)
            results=await asyncio.gather(*self.tasks.values(),return_exceptions=True)
            beat.cancel()
            await asyncio.gather(beat,return_exceptions=True)
            for i,client in self.clients.items():
                if i:
                    client.api.requests.close()
            for result in results:
                if isinstance(result,BaseException):
                    raise result
