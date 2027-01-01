"""Persist V10 author subscription rules without a relationship-edge table."""
from __future__ import annotations
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.v10 import Author, SyncSubscription
from app.repositories.v10_archive import ArchiveRepository, upsert, now


class SubscriptionRepository:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.archive = ArchiveRepository(session)

    async def author_subscription(self, author_id, restrict='public', *, lock=False):
        stmt = select(SyncSubscription).where(SyncSubscription.type=='author', SyncSubscription.target_id==str(author_id), SyncSubscription.restrict_mode==restrict)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def observe_author(self, author_id, *, reason, name='', account=None, main_follow=False, restrict='public'):
        """Register author evidence; only a main-account follow may request exploration.

        Existing settings are preserved. Legacy-unknown discovery state is not
        silently replayed: only a known non-follow -> follow transition can
        request discovery. A bookmarked-only author gets a disabled subscription.
        New related-follow subscriptions include images and novels; dispatch must
        still pass the separate disk/compression readiness policy.
        The caller is responsible for authenticating the main-account evidence.
        """
        if reason not in ('direct_follow','direct_bookmark','related_follow','related_bookmark') or (main_follow != (reason=='direct_follow')):
            raise ValueError('Invalid author discovery evidence')
        if restrict not in ('public','private'):
            raise ValueError('Invalid restrict mode')
        aid = str(author_id)
        # Lock parent before subscription, and never treat a migrated unknown
        # author as a newly observed direct follow without reliable evidence.
        before = (await self.session.execute(select(Author.discovery_type).where(Author.id==aid).with_for_update())).scalar_one_or_none()
        await self.archive.author(aid,name=name,account=account,discovery_type=reason)
        existing = await self.author_subscription(aid, restrict, lock=True)
        state = 'pending' if main_follow and before not in ('direct_follow','legacy_unknown') else ('legacy_unknown' if main_follow and before=='legacy_unknown' else 'not_requested')
        # An author first discovered by direct follow has no earlier evidence.
        values = dict(type='author',target_id=aid,restrict_mode=restrict,include_illust=reason in ('direct_follow','direct_bookmark','related_follow'),include_novel=True,expand_series=False,enabled=reason!='related_bookmark',interval_seconds=86400,related_discovery_state=state,next_run_at=now())
        if existing is None:
            await self.session.execute(upsert(self.session,SyncSubscription,values,['type','target_id','restrict_mode'],{}))
            existing = await self.author_subscription(aid,restrict,lock=True)
        if main_follow and before not in ('direct_follow','legacy_unknown') and existing.related_discovery_state=='not_requested':
            existing.related_discovery_state='pending'
        # Direct follow/bookmark does not overwrite explicit local category or
        # enabled choices, including a previously disabled related bookmark.
        await self.session.flush()
        return existing

    async def complete_discovery(self, subscription_id):
        result = await self.session.execute(update(SyncSubscription).where(SyncSubscription.id==subscription_id,SyncSubscription.type=='author',SyncSubscription.related_discovery_state=='pending').values(related_discovery_state='completed',related_discovery_completed_at=now()))
        return result.rowcount==1

    async def pending_discovery(self, limit=100):
        if not 1<=limit<=1000:
            raise ValueError('Invalid discovery batch size')
        return list((await self.session.scalars(select(SyncSubscription).where(SyncSubscription.type=='author',SyncSubscription.enabled.is_(True),SyncSubscription.related_discovery_state=='pending').order_by(SyncSubscription.id).limit(limit))).all())
