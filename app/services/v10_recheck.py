"""Bounded primary-only remote recheck scheduling and manual requeue.

No direct Pixiv request here. Only publish account-pinned jobs and reserve
observations after queue acceptance; failure/recovery remains the consumer's job.
"""
from datetime import timedelta
from sqlalchemy import and_, or_, select, func
from app.models.v10 import Work, Author, ResourceStatus
from app.repositories.v10_archive import ArchiveRepository, now
from app.queues.v10_archive_dispatch import SyncControl, positive_id
from app.core.redis_lock import RenewingRedisLock

REMOTE_STATES=('suspected_missing','restricted','long_unavailable')
LOCAL_STATES=('local_repair_required','archive_failed','retry_exhausted')


class RecheckService:
    def __init__(self,sessions,redis,queue,account,*,interval_seconds=604800,reservation_seconds=3600):
        self.sessions,self.redis,self.queue=sessions,redis,queue
        self.account=positive_id(account)
        self.control=SyncControl(redis)
        self.interval,self.reservation=interval_seconds,reservation_seconds

    def _resource_query(self,local=False):
        return (select(ResourceStatus,Work.type,func.coalesce(Work.author_id,ResourceStatus.author_id))
            .outerjoin(Work,and_(Work.work_kind==ResourceStatus.resource_type,Work.pixiv_id==ResourceStatus.resource_id))
            .join(Author,Author.id==func.coalesce(Work.author_id,ResourceStatus.author_id))
            .where(ResourceStatus.scope==('local:' if local else 'primary:')+self.account,
                   ResourceStatus.resource_type.in_(('novel','illust')),Author.id!='0',
                   ResourceStatus.status.in_(LOCAL_STATES if local else REMOTE_STATES)))

    async def list(self,limit=100,offset=0,mode=None):
        async with self.sessions() as s:
            q=(select(ResourceStatus,Author.id.label('known_author'))
                .outerjoin(Work,and_(Work.work_kind==ResourceStatus.resource_type,Work.pixiv_id==ResourceStatus.resource_id))
                .outerjoin(Author,Author.id==func.coalesce(Work.author_id,ResourceStatus.author_id))
                .where(ResourceStatus.status!='recovered'))
            if mode is not None:
                q=q.where(ResourceStatus.scope==('local:' if mode=='local' else 'primary:')+self.account)
            # All scopes are visible for inspection; only verified primary work
            # rows with author evidence are dispatchable by the current scheduler.
            q=q.order_by(ResourceStatus.last_failed_at.desc(),ResourceStatus.resource_type,
                         ResourceStatus.resource_id,ResourceStatus.scope).offset(offset).limit(limit)
            rows=(await s.execute(q)).all()
            return [dict(resource_type=r.resource_type,resource_id=r.resource_id,scope=r.scope,
                    status=r.status,title=r.title,author_id=r.author_id,archived=r.archived,
                    missing_count=r.missing_count,next_check_at=r.next_check_at,
                    last_queued_at=r.last_queued_at,last_error_type=r.last_error_type,
                    failure_count=r.failure_count,
                    dispatchable=(r.resource_type in ('novel','illust') and aid not in (None,'0')
                        and ((r.scope=='primary:'+self.account and r.status in REMOTE_STATES)
                             or (r.scope=='local:'+self.account and r.status in LOCAL_STATES)))) for r,aid in rows]

    async def dispatch(self,*,manual=False,limit=5,after_kind=None,after_id=None,local=False):
        if (local and not manual):raise ValueError('Local repair requires explicit manual request')
        if not 1<=limit<=100 or bool(after_kind)!=bool(after_id) or (after_kind and after_kind not in ('novel','illust')):
            raise ValueError('Invalid recheck batch or cursor')
        if after_id:after_id=positive_id(after_id)
        empty=dict(queued=0,duplicate=0,scanned=0,next_cursor=None)
        if await self.control.paused():return dict(**empty,outcome='paused')
        lease=RenewingRedisLock(self.redis,'pixiv:v10:recheck:producer',ttl_seconds=120,wait_seconds=0)
        if not await lease.acquire():return dict(**empty,outcome='busy')
        try:
            async with self.sessions() as s:
                await ArchiveRepository(s).assert_schema()
                at=now()
                query=self._resource_query(local)
                if manual:
                    if after_kind:
                        query=query.where(or_(ResourceStatus.resource_type>after_kind,
                            and_(ResourceStatus.resource_type==after_kind,ResourceStatus.resource_id>after_id)))
                    query=query.order_by(ResourceStatus.resource_type,ResourceStatus.resource_id)
                else:
                    query=query.where(or_(ResourceStatus.next_check_at.is_(None),ResourceStatus.next_check_at<=at),
                        or_(ResourceStatus.last_queued_at.is_(None),
                            ResourceStatus.last_queued_at<=at-timedelta(seconds=self.reservation)))
                    query=query.order_by(ResourceStatus.next_check_at,ResourceStatus.resource_id)
                rows=(await s.execute(query.limit(limit))).all()
                outcome='complete'
                stats=dict(empty)
                for row,typ,aid in rows:
                    lease.ensure_alive()
                    if not await lease.lock.owned():raise RuntimeError('Recheck lease lost')
                    result=await self.queue.enqueue(account_id=self.account,work_type=typ or row.resource_type,
                        pixiv_id=row.resource_id,author_id=aid,recheck=True,manual_recheck=manual,repair=local)
                    if result not in ('queued','duplicate'):
                        outcome=result;break
                    row.last_queued_at=at
                    stats[result]+=1
                    stats['scanned']+=1
                    stats['next_cursor']={'kind':row.resource_type,'id':row.resource_id}
                # A bounded separate batch of intact active works. Historical
                # negative states are handled above, not inferred from helpers.
                if not manual and outcome=='complete' and stats['scanned']<limit:
                    cutoff=at-timedelta(seconds=self.interval)
                    works=(await s.scalars(select(Work).where(Work.status=='active',
                        or_(Work.last_checked_at.is_(None),Work.last_checked_at<=cutoff),
                        or_(Work.next_recheck_at.is_(None),Work.next_recheck_at<=at))
                        .order_by(Work.next_recheck_at,Work.last_checked_at,Work.id)
                        .limit(limit-stats['scanned']))).all()
                    for work in works:
                        lease.ensure_alive()
                        if not await lease.lock.owned():raise RuntimeError('Recheck lease lost')
                        result=await self.queue.enqueue(account_id=self.account,work_type=work.type,
                            pixiv_id=work.pixiv_id,author_id=work.author_id,recheck=True)
                        if result not in ('queued','duplicate'):
                            outcome=result;break
                        work.next_recheck_at=at+timedelta(seconds=self.reservation)
                        stats[result]+=1;stats['scanned']+=1
                lease.ensure_alive()
                if not await lease.lock.owned():raise RuntimeError('Recheck lease lost')
                await s.commit()
                if manual and outcome=='complete' and len(rows)<limit:
                    stats['next_cursor']=None
                return dict(**stats,outcome=outcome)
        finally:
            await lease.release()

    async def repair_work(self,kind,pixiv_id):
        """Explicit targeted current-work audit/repair even without a ledger row."""
        if kind not in ('novel','illust'):raise ValueError('Invalid work namespace')
        wid=positive_id(pixiv_id)
        if await self.control.paused():return {'outcome':'paused'}
        async with self.sessions() as s:
            repo=ArchiveRepository(s)
            await repo.assert_schema()
            work=await repo.get(kind,wid)
            if work is None:return None
            if work.author_id=='0':raise ValueError('Missing verified author identity')
            result=await self.queue.enqueue(account_id=self.account,work_type=work.type,
                pixiv_id=wid,author_id=work.author_id,recheck=True,manual_recheck=True,repair=True)
            return {'outcome':result}
