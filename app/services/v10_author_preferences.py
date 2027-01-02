"""Local author subscription preferences, never a Pixiv account mutation."""
from sqlalchemy import select

from app.core.redis_lock import RenewingRedisLock
from app.models.v10 import Author, SyncSubscription
from app.queues.v10_archive_dispatch import positive_id
from app.repositories.v10_archive import ArchiveRepository, V10Conflict, now
from app.repositories.v10_subscriptions import SubscriptionRepository


class AuthorPreferences:
    FIELDS = frozenset(('enabled', 'include_novel', 'include_illust'))

    def __init__(self, sessions, redis, main_account_id):
        self.sessions, self.redis = sessions, redis
        self.account = positive_id(main_account_id)

    def _view(self, row):
        return dict(restrict_mode=row.restrict_mode, enabled=row.enabled,
                    include_novel=row.include_novel, include_illust=row.include_illust,
                    editable=row.account_id in (None, self.account),
                    related_discovery_state=row.related_discovery_state)

    async def get(self, author_id):
        aid = positive_id(author_id)
        async with self.sessions() as s:
            await ArchiveRepository(s).assert_schema()
            if await s.get(Author, aid) is None:
                return None
            rows = (await s.scalars(select(SyncSubscription).where(
                SyncSubscription.type == 'author', SyncSubscription.target_id == aid
            ).order_by(SyncSubscription.restrict_mode))).all()
            return dict(author_id=aid, subscriptions=[self._view(row) for row in rows])

    async def patch(self, author_id, restrict, changes):
        aid = positive_id(author_id)
        if (restrict not in ('public', 'private') or not changes
                or not set(changes) <= self.FIELDS
                or any(type(value) is not bool for value in changes.values())):
            raise ValueError('Invalid author sync preferences')
        async with self.sessions() as s:
            await ArchiveRepository(s).assert_schema()
            if await s.get(Author, aid) is None:
                return None
            existing = await SubscriptionRepository(s).author_subscription(aid, restrict)
            sid = existing.id if existing else None

        # A new subscription can only be created for a known author. No
        # following evidence is invented, and no private subscription is created.
        if sid is None:
            if restrict != 'public':
                raise ValueError('Only an existing private subscription may be edited')
            async with self.sessions() as s:
                author = await s.scalar(select(Author).where(Author.id == aid).with_for_update())
                if author is None:
                    return None
                repo = SubscriptionRepository(s)
                if await repo.author_subscription(aid, restrict, lock=True) is not None:
                    raise V10Conflict('Subscription appeared concurrently; retry')
                row = SyncSubscription(type='author', target_id=aid, restrict_mode=restrict,
                    enabled=False, include_novel=True, include_illust=False,
                    expand_series=False, interval_seconds=86400,
                    related_discovery_state='not_requested')
                for key, value in changes.items():
                    setattr(row, key, value)
                row.next_run_at = now() if row.enabled else None
                s.add(row)
                await s.flush()
                result = self._view(row)
                await s.commit()
                return result

        # The scanner holds the same lease across fetching, publishing and
        # checkpointing a page. Don't acknowledge a preference change midway.
        lease = RenewingRedisLock(self.redis, f'pixiv:v10:subscription:{sid}',
                                  ttl_seconds=120, wait_seconds=0)
        if not await lease.acquire():
            raise V10Conflict('Author sync page is running; retry shortly')
        try:
            async with self.sessions() as s:
                row = await SubscriptionRepository(s).author_subscription(aid, restrict, lock=True)
                if row is None or row.id != sid:
                    raise V10Conflict('Subscription changed; retry')
                if row.account_id not in (None, self.account):
                    raise V10Conflict('Subscription belongs to another account')
                if any(getattr(row, key) != value for key, value in changes.items()):
                    for key, value in changes.items():
                        setattr(row, key, value)
                    # Restart at the head after changing preferences, preserving
                    # completed relationship discovery and all archived works.
                    row.scan_state_json = None
                    row.frontier_json = None
                    row.next_run_at = now() if row.enabled else None
                    row.last_error = None
                result = self._view(row)
                lease.ensure_alive()
                if not await lease.lock.owned():
                    raise V10Conflict('Subscription lease lost; retry')
                await s.commit()
                return result
        finally:
            await lease.release()
