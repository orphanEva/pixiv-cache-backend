"""Persist scheduler failure backoff without changing scan state."""
from datetime import timedelta
from sqlalchemy import select
from app.models.v10 import SyncSubscription
from app.repositories.v10_archive import now


async def record_sync_backoff(sessions,sid,lease,exc,*,seconds=60):
    async with sessions() as s:
        row=(await s.scalars(select(SyncSubscription).where(SyncSubscription.id==sid).with_for_update())).one_or_none()
        if row is None or not row.enabled:return
        lease.ensure_alive()
        if not await lease.lock.owned():return
        row.last_error=type(exc).__name__[:1000]
        row.last_run_at=now()
        row.next_run_at=now()+timedelta(seconds=seconds)
        await s.commit()
