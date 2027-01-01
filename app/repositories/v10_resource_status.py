"""Minimal V10 durable archive failure ledger, separate remote and local scope.

Only verified primary observations are recorded as remote denials. Local
failures are never permission evidence. Commit before acknowledging terminal
Redis tasks; replay is safe and spaced missing counts do not inflate.
"""
from datetime import timedelta
from sqlalchemy import select,update

from app.models.v10 import Author, ResourceStatus, Work
from app.repositories.v10_archive import ArchiveRepository,now,upsert


class ResourceLedger:
    def __init__(self,sessions,*,first_seconds=86400,second_seconds=604800,long_seconds=2592000):
        if not 1<=first_seconds<=second_seconds<=long_seconds:
            raise ValueError('Invalid resource cooldown')
        self.sessions=sessions
        self.first,self.second,self.long=first_seconds,second_seconds,long_seconds

    @staticmethod
    def _key(claim,local):
        return dict(resource_type=claim.kind,resource_id=str(claim.pixiv_id),
                    scope=('local:' if local else 'primary:')+claim.account_id)

    async def cooldown(self,claim,*,local=False):
        async with self.sessions() as s:
            row=await s.get(ResourceStatus,self._key(claim,local))
            return row is not None and row.status!='recovered' and row.next_check_at is not None and row.next_check_at>now()

    async def unresolved(self,claim):
        async with self.sessions() as s:
            row=await s.get(ResourceStatus,self._key(claim,False))
            return row is not None and row.status!='recovered'

    async def failure(self,claim,*,status,error_type,local,guard):
        allowed=('local_repair_required','archive_failed','retry_exhausted') if local else ('suspected_missing','restricted')
        if status not in allowed:raise ValueError('Invalid failure scope/status')
        at=now(); key=self._key(claim,local)
        async with self.sessions() as s:
            repo=ArchiveRepository(s)
            await repo.assert_schema()
            work=await repo.get(claim.kind,claim.pixiv_id)
            aid=work.author_id if work else claim.author_id
            if await s.get(Author,aid) is None:
                aid=None # FK-safe if evidence disappeared; never create fake owner
            values=dict(**key,status=status,failure_count=0,missing_count=0,first_failed_at=at,last_failed_at=at,
                        last_checked_at=at,archived=bool(work),author_id=aid,title=work.title if work else None)
            await s.execute(upsert(s,ResourceStatus,values,list(key),{}))
            row=(await s.scalars(select(ResourceStatus).filter_by(**key).with_for_update())).one()
            same=row.status==status or (status=='suspected_missing' and row.status=='long_unavailable')
            if not same or row.failure_count==0:
                row.first_failed_at=at;row.failure_count=0;row.missing_count=0
                row.last_counted_at=None
            # Replaying a terminal observation before its cooldown is due does
            # not count as a new independent failure.
            previous_interval=self.long if local else self.first if row.missing_count<=1 else self.second if row.missing_count==2 else self.long
            if row.last_counted_at is None or row.last_counted_at+timedelta(seconds=previous_interval)<=at:
                row.failure_count+=1
                if status=='suspected_missing':row.missing_count+=1
                row.last_counted_at=at
                interval=self.long if local else self.first if row.missing_count<=1 else self.second if row.missing_count==2 else self.long
                row.next_check_at=at+timedelta(seconds=interval)
            row.status='long_unavailable' if status=='suspected_missing' and row.missing_count>=3 else status
            row.last_checked_at=at;row.last_failed_at=at;row.last_error_type=error_type[:64]
            row.archived=bool(work) or row.archived
            if aid:row.author_id=aid
            await guard()
            await s.commit()

    async def recovered(self,claim,*,remote,guard):
        async with self.sessions() as s:
            for local in (True,False) if remote else (True,):
                await s.execute(update(ResourceStatus).filter_by(**self._key(claim,local)).where(
                    ResourceStatus.status!='recovered').values(status='recovered',failure_count=0,missing_count=0,
                    last_seen_at=now(),last_checked_at=now(),next_check_at=None,last_error_type=None,archived=True))
            await guard()
            await s.commit()
