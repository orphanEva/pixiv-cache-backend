"""V10 explicit/followed series scan and bounded resumable archive handoff."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from sqlalchemy import select, update
from app.services.v10_monitor import update as monitor_update
from app.core.errors import PixivAuthenticationError, PixivUnavailableError
from app.core.redis_lock import RenewingRedisLock
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.services.v10_download_admission import check_download
from app.models.v10 import Author, Series, SeriesMember, SyncSubscription
from app.queues.v10_archive_dispatch import SyncControl, positive_id
from app.repositories.v10_archive import ArchiveRepository, V10Conflict, now
from app.repositories.v10_series import SeriesRepository
from app.repositories.v10_sync_backoff import record_sync_backoff
import logging

logger=logging.getLogger(__name__)

SERIES_TYPES=('novel_series','manga_series','followed_series','watchlist')


@dataclass(frozen=True)
class SeriesStep:
    outcome:str
    count:int=0
    reason:str|None=None


class SeriesSyncService:
    def __init__(self,sessions,redis,client,queue,*,main_account_id,archive_root,disk_policy=None,batch_size=128,max_members=2000,deferred_seconds=60,secondary_gate=None):
        if getattr(client,'public_only',False) or not 1<=batch_size<=500 or not 1<=max_members<=10000 or not 1<=deferred_seconds<=3600:
            raise ValueError('Invalid series sync settings')
        self.sessions,self.redis,self.client,self.queue=sessions,redis,client,queue
        self.account=positive_id(main_account_id)
        self.control=SyncControl(redis)
        self.root=archive_root
        self.disk=disk_policy or DiskAdmissionPolicy()
        self.secondary_gate=secondary_gate
        self.batch_size,self.max_members,self.deferred_seconds=batch_size,max_members,deferred_seconds

    async def _identity(self,web=False):
        if positive_id(await self.client.get_authenticated_user_id())!=self.account:
            raise PixivAuthenticationError('Primary account identity mismatch')
        if web and positive_id(await self.client.get_authenticated_web_user_id(force=True))!=self.account:
            raise PixivAuthenticationError('Web account identity mismatch')

    async def _guard(self,lease):
        lease.ensure_alive()
        if not await lease.lock.owned():
            raise PixivUnavailableError('Series sync lease lost')

    async def _row(self,s,sid,lock=False):
        stmt=select(SyncSubscription).where(SyncSubscription.id==sid)
        if lock:stmt=stmt.with_for_update()
        return (await s.scalars(stmt)).one_or_none()

    @staticmethod
    def _signature(row):
        return (row.type,row.target_id,row.enabled,row.account_id,row.include_novel,row.include_illust,
                row.restrict_mode,row.interval_seconds,deepcopy(row.frontier_json),deepcopy(row.scan_state_json))

    async def step(self,sid):
        if await self.control.paused():return SeriesStep('paused')
        lease=RenewingRedisLock(self.redis,f'pixiv:v10:subscription:{int(sid)}',ttl_seconds=120,wait_seconds=0)
        if not await lease.acquire():return SeriesStep('busy')
        try:return await self._step(sid,lease)
        except Exception as exc:
            try:await record_sync_backoff(self.sessions,sid,lease,exc,seconds=self.deferred_seconds)
            except Exception:logger.warning('v10_series_backoff_failed',extra={'subscription_id':sid})
            raise
        finally:await lease.release()

    def _save(self,row,state,*,done=False,deferred=False):
        row.account_id=self.account
        row.scan_state_json=None if done else state
        row.last_run_at=now()
        row.last_error=None
        if done:row.last_success_at=now()
        row.next_run_at=now()+timedelta(seconds=row.interval_seconds if done else self.deferred_seconds if deferred else 0)

    async def _step(self,sid,lease):
        async with self.sessions() as s:
            await ArchiveRepository(s).assert_schema()
            row=await self._row(s,sid)
            if row is None or not row.enabled or row.type not in SERIES_TYPES:return SeriesStep('disabled_or_unsupported')
            if row.account_id and row.account_id!=self.account:
                raise PixivAuthenticationError('Series subscription account mismatch')
            sig=self._signature(row)
            monitor_update(phase=row.type, pixiv_id=str(row.target_id) if row.type.endswith("_series") else None)
        if await self.control.paused():return SeriesStep('paused')
        await self._identity()
        state=deepcopy(row.scan_state_json)
        if not isinstance(state,dict) or state.get('v10_series_sync')!=1:
            state=dict(v10_series_sync=1,account=self.account)
        elif state.get('account')!=self.account:
            raise PixivAuthenticationError('Series cursor account mismatch')
        if row.type in ('watchlist','followed_series'):
            return await self._followed(sid,row,sig,state,lease)
        kind=row.type.split('_')[0]
        if not (row.include_novel if kind=='novel' else row.include_illust):
            async with self.sessions() as s:
                current=await self._row(s,sid,True)
                if current is None or self._signature(current)!=sig:raise V10Conflict('Subscription changed')
                if await self.control.paused():return SeriesStep('paused')
                self._save(current,None,done=True)
                await self._guard(lease)
                await s.commit()
            return SeriesStep('complete')
        target=positive_id(row.target_id)
        if 'ids' not in state:
            if await self.control.paused():return SeriesStep('paused')
            discovery=await (self.client.discover_novel_series(int(target)) if kind=='novel' else self.client.discover_manga_series(int(target)))
            await self._identity()
            if await self.control.paused():return SeriesStep('paused')
            async with self.sessions() as s:
                current=await self._row(s,sid,True)
                if current is None or self._signature(current)!=sig:raise V10Conflict('Subscription changed')
                marker=current.frontier_json if isinstance(current.frontier_json,dict) else {}
                catalog=await SeriesRepository(s).reconcile(kind,target,discovery,
                    direct_evidence=marker.get('v10_direct_series_account')==self.account,max_members=self.max_members)
                state.update(series_id=catalog.id,ids=list(catalog.member_ids),position=0)
                self._save(current,state,done=not catalog.member_ids)
                if await self.control.paused():return SeriesStep('paused')
                await self._guard(lease)
                await s.commit()
            return SeriesStep('discovered',len(catalog.member_ids))
        ids=state['ids']
        position=state['position']
        if (not isinstance(ids,list) or len(ids)>self.max_members or not isinstance(position,int)
                or not 0<=position<=len(ids) or any(positive_id(w)!=w for w in ids)):
            raise ValueError('Invalid series cursor')
        batch=ids[position:position+self.batch_size]
        async with self.sessions() as s:
            series=await s.get(Series,state['series_id'])
            if series is None or series.type!=kind or series.pixiv_id!=target:raise V10Conflict('Series cursor mismatch')
            aid=series.author_id
            author=await s.get(Author,aid)
            source=author.discovery_type
            members={m.pixiv_work_id:m for m in (await s.scalars(select(SeriesMember).where(
                SeriesMember.series_id==series.id,SeriesMember.pixiv_work_id.in_(batch)))).all()}
            if set(members)!=set(batch):raise V10Conflict('Series cursor member mismatch')
        accepted=[]
        deferred=None
        for wid in batch:
            if await self.control.paused():
                deferred='paused';break
            if members[wid].work_id is None:
                decision=await check_download(self.disk,self.root,self.secondary_gate,work_type=kind,discovery_type=source)
                if not decision.allowed:
                    deferred=decision.reason;break
            await self._guard(lease)
            result=await self.queue.enqueue(account_id=self.account,work_type=kind,pixiv_id=wid,author_id=aid)
            if result not in ('queued','duplicate'):
                deferred=result;break
            accepted.append(wid)
        async with self.sessions() as s:
            current=await self._row(s,sid,True)
            if current is None or self._signature(current)!=sig:raise V10Conflict('Subscription changed')
            if await self.control.paused():return SeriesStep('paused',len(accepted))
            if accepted:
                await s.execute(update(SeriesMember).where(SeriesMember.series_id==state['series_id'],
                    SeriesMember.pixiv_work_id.in_(accepted),SeriesMember.status!='archived').values(status='queued',last_error=None))
            state['position']+=len(accepted)
            done=state['position']==len(ids)
            self._save(current,state,done=done,deferred=bool(deferred))
            await self._guard(lease)
            await s.commit()
        return SeriesStep('deferred' if deferred else 'complete' if done else 'page',len(accepted),deferred)

    async def _followed(self,sid,row,sig,state,lease):
        if row.target_id not in ('self',self.account,'novel' if row.type=='watchlist' else 'self'):
            raise PixivAuthenticationError('Unsupported watchlist account')
        lanes=[k for k,enabled in [('novel',row.include_novel),('manga',row.include_illust and row.type!='watchlist')] if enabled]
        remaining=[k for k in lanes if k not in state.get('done',[])]
        kind=remaining[0] if remaining else None
        items=[]
        if kind:
            await self._identity(web=True)
            if await self.control.paused():return SeriesStep('paused')
            items=await self.client.discover_followed_series(kind)
            await self._identity(web=True)
            if not isinstance(items,list) or len(items)>self.max_members:raise ValueError('Invalid watched series list')
            ids=[positive_id(item.get('series_id')) for item in items if isinstance(item,dict) and item.get('series_type')==kind]
            if len(ids)!=len(items) or len(set(ids))!=len(ids):raise ValueError('Invalid watched series identity')
        async with self.sessions() as s:
            current=await self._row(s,sid,True)
            if current is None or self._signature(current)!=sig:raise V10Conflict('Subscription changed')
            if await self.control.paused():return SeriesStep('paused')
            repo=SeriesRepository(s)
            if kind:
                for target in sorted(ids,key=int):
                    await repo.subscribe(kind,target,interval_seconds=max(60,row.interval_seconds),
                                         account_id=self.account,direct_evidence=True)
                state.setdefault('done',[]).append(kind)
            done=not kind or all(k in state['done'] for k in lanes)
            self._save(current,state,done=done)
            await self._guard(lease)
            await s.commit()
        return SeriesStep('complete' if done else 'page',len(items))
