"""Update basic author metadata independently of author discovery."""
from __future__ import annotations

from dataclasses import dataclass

import httpx
from sqlalchemy import select, or_
from app.core.errors import PixivAuthenticationError, PixivRemoteError, PixivUnavailableError, PixivNotFoundError, PixivRestrictedError
from app.core.redis_lock import RenewingRedisLock
from app.core.v10_disk_policy import DiskAdmissionPolicy
from app.models.v10 import Author
from app.queues.v10_archive_dispatch import positive_id, SyncControl
from app.repositories.v10_archive import ArchiveRepository

from app.services.v10_monitor import error_details, logger, update


@dataclass(frozen=True)
class ProfileResult:
    outcome: str
    avatar_updated: bool = False


class AuthorProfileService:
    def __init__(self,sessions,redis,client,avatars,*,main_account_id,disk_policy=None,auxiliary=None):
        if getattr(client,'public_only',False):
            raise ValueError('Primary client required')
        self.sessions,self.redis,self.client,self.avatars = sessions,redis,client,avatars
        self.account=positive_id(main_account_id)
        self.control=SyncControl(redis)
        self.disk=disk_policy or DiskAdmissionPolicy()
        self.auxiliary=auxiliary

    async def _identity(self):
        if positive_id(await self.client.get_authenticated_user_id())!=self.account:
            raise PixivAuthenticationError('Primary account identity mismatch')

    async def missing_batch(self, *, after_id=None, limit=100):
        """Keyset backfill for all known authors, including disabled subscriptions.

        The scheduler owns the cursor and retry timing; no new author fields.
        """
        if not 1<=limit<=500:
            raise ValueError('Invalid author profile batch size')
        if await self.control.paused():
            return []
        async with self.sessions() as session:
            await ArchiveRepository(session).assert_schema()
            stmt=select(Author.id).where(or_(Author.avatar_path.is_(None),Author.description.is_(None)))
            if after_id is not None:
                # SQL keyset cursor is the exact stored key, not a remote ID.
                # Legacy migration accepts zero and leading-zero IDs. Normalizing
                # or rejecting them here can stall or skip the remaining authors.
                if not isinstance(after_id,str) or len(after_id)>32:
                    raise ValueError('Invalid author profile cursor')
                stmt=stmt.where(Author.id>after_id)
            return list((await session.scalars(stmt.order_by(Author.id).limit(limit))).all())

    async def refresh(self, author_id, *, helper_only=False):
        try:
            aid=positive_id(author_id)
        except ValueError:
            return ProfileResult('skipped_invalid_author_id')
        if aid!=str(author_id):
            return ProfileResult('skipped_invalid_author_id')
        if await self.control.paused():
            return ProfileResult('paused')
        lease=RenewingRedisLock(self.redis,f'pixiv:v10:author-profile:{aid}',ttl_seconds=120,wait_seconds=0)
        if not await lease.acquire():
            return ProfileResult('busy')
        try:
            async with self.sessions() as session:
                await ArchiveRepository(session).assert_schema()
                author=await session.get(Author,aid)
                if author is None:
                    return ProfileResult('unknown_author')
                discovery=author.discovery_type
            if await self.control.paused():
                return ProfileResult('paused')
            reader=self.account
            profile=None
            slot=self.auxiliary.acquire() if self.auxiliary else None
            if helper_only and slot is None:
                return ProfileResult('busy')
            if slot:
                try:
                    profile=await self.auxiliary.read(slot,'get_author_profile',int(aid))
                    reader=slot.account_id
                except (PixivNotFoundError,PixivRestrictedError):
                    # Only primary may interpret an account-relative denial.
                    pass
            if await self.control.paused():
                return ProfileResult('paused')
            if profile is None:
                update(account_id=self.account)
                await self._identity()
                profile=await self.client.get_author_profile(int(aid))
                await self._identity()
            if str(profile.pixiv_id)!=aid:
                raise ValueError('Profile identity mismatch')
            if await self.control.paused():
                return ProfileResult('paused')
            path=None
            decision=self.disk.check(self.avatars.root,work_type='novel',discovery_type=discovery)
            if profile.avatar_url and decision.allowed:
                try:
                    path=await self.avatars.fetch(aid,profile.avatar_url)
                except (OSError,ValueError,httpx.HTTPError,PixivRemoteError) as exc:
                    # Keep prior valid avatar; do not log signed URLs or text.
                    details=error_details(exc)
                    logger.warning('worker=author_avatar account=%s author=%s outcome=error type=%s code=%s at=%s',
                                   reader,aid,details['error_type'],details.get('error_code','-'),details['location'])
            async with self.sessions() as session:
                author=(await session.scalars(select(Author).where(Author.id==aid).with_for_update())).one_or_none()
                if author is None:
                    return ProfileResult('unknown_author')
                if await self.control.paused():
                    return ProfileResult('paused')
                if profile.name:
                    author.name=profile.name[:128]
                if profile.account:
                    author.account=profile.account[:128]
                if profile.description is not None:
                    # MySQL TEXT maximum encoded size; don't truncate mid-character.
                    author.description=profile.description.encode('utf-8')[:65535].decode('utf-8','ignore')
                changed=bool(path and path!=author.avatar_path)
                if path:
                    author.avatar_path=path
                lease.ensure_alive()
                if not await lease.lock.owned():
                    raise PixivUnavailableError('Profile lease lost')
                await session.commit()
            return ProfileResult('updated',changed)
        finally:
            await lease.release()
