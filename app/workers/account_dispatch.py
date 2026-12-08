"""One dispatcher, one pending lease owner, one in-flight job per account."""
from __future__ import annotations

import asyncio
import logging
from sqlalchemy import select

from app.clients.account_client_pool import new_client
from app.core.errors import PixivAuthError
from app.core.maintenance import maintenance_active
from app.db.session import SessionLocal
from app.models.work import PixivWork, SyncSource, SyncSourceType, SyncRestrict, work_identity

logger = logging.getLogger(__name__)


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
        self.states[0] = 'ready'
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
        try:
            main = str(await self.worker.client.get_authenticated_user_id())
            if main != self.worker.settings.pixiv_primary_user_id.strip():
                raise PixivAuthError('Primary configured identity mismatch')
        except Exception:
            for p in self.profiles:
                if p.enabled:
                    self.states[p.index] = 'auth_failed'
            logger.warning('account_pool_primary_identity_failed')
            return
        for p in self.profiles:
            if self.worker.stop_event.is_set():
                return
            if not p.enabled:
                continue
            try:
                identity = await self.clients[p.index].get_account_identity(force=True)
                if str(identity.get('app_user_id')) != p.user_id or (p.cookie and str(identity.get('web_user_id')) != p.user_id):
                    raise PixivAuthError('Auxiliary account identity mismatch')
                self.states[p.index] = 'ready'
            except Exception as exc:
                self.states[p.index] = 'auth_failed'
                logger.warning('archive_account_auth_failed',extra={'execution_account':f'account-{p.index}','error_type':type(exc).__name__})

    def reap(self):
        for i,task in list(self.tasks.items()):
            if task.done():
                del self.tasks[i]
                task.result()

    def available(self, shared):
        candidates = [i for i,s in self.states.items() if s=='ready' and i not in self.tasks and (shared or i==0)]
        if not candidates:
            return None
        return next((i for i in candidates if i>self.last),candidates[0])

    async def execute(self, i, stream_id, job_id):
        self.states[i] = 'busy'
        try:
            auth_failed = await self.worker._process(stream_id, job_id, account_index=i, client=self.clients[i])
            self.states[i] = 'auth_failed' if i and auth_failed else 'ready'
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
                if await maintenance_active(self.worker.redis):
                    await asyncio.sleep(2)
                    continue
                if not await self.worker.circuit.wait_for_consumer(self.worker.stop_event):
                    break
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
                shared = await eligible(job)
                while not self.worker.stop_event.is_set():
                    self.reap()
                    if pending_lease.done():
                        pending_lease.result()
                    if beat.done():
                        beat.result()
                    if not await self.worker.circuit.wait_for_consumer(self.worker.stop_event):
                        break
                    i = self.available(shared)
                    if i is not None:
                        self.last=i
                        self.tasks[i]=asyncio.create_task(self.execute(i,stream_id,job_id))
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
