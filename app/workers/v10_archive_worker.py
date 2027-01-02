"""Consume V10 archive queue with account, storage and live admission guards."""
from __future__ import annotations
import asyncio
import logging
from dataclasses import dataclass

from app.core.errors import (ArchiveStorageError,PixivAuthError,PixivAuthenticationError,
    PixivAuthenticationUnavailableError,PixivRemotePausedError,PixivRequestGateUnavailableError,PixivRateLimitedError,PixivNotFoundError,PixivRestrictedError,
    PixivUnavailableError,PrimaryArchiveRequired,is_retryable_archive_error)
from app.models.v10 import Author
from app.services.v10_download_admission import check_download
from app.queues.v10_archive_dispatch import SyncControl,positive_id
from app.repositories.v10_archive import ArchiveRepository,V10Conflict
from app.repositories.v10_resource_status import ResourceLedger
from app.services.v10_monitor import update

logger=logging.getLogger(__name__)


class Deferred(Exception):
    pass


@dataclass(frozen=True)
class WorkerResult:
    outcome:str
    reason:str|None=None


class ArchiveWorker:
    def __init__(self,sessions,queue,archive,*,client,main_account_id,mount,disk_policy,ledger=None,
                 max_attempts=4,delay_ms=60_000,auxiliary=None,secondary_gate=None):
        if not 1<=max_attempts<=10 or not 1<=delay_ms<=3_600_000:
            raise ValueError('Invalid worker retry settings')
        if getattr(client,'public_only',False) or not archive.primary or archive.client is not client:
            raise ValueError('Primary archive worker required')
        self.sessions,self.queue,self.archive=sessions,queue,archive
        self.client,self.account=client,positive_id(main_account_id)
        self.mount,self.disk=mount,disk_policy
        self.secondary_gate=secondary_gate
        if archive.storage.root!=mount.root:
            raise ValueError('Archive worker root differs from guarded mount')
        self.control=SyncControl(queue.redis)
        self.ledger=ledger or ResourceLedger(sessions)
        self.max_attempts,self.delay_ms=max_attempts,delay_ms
        self.auxiliary=auxiliary

    async def _load(self,claim):
        async with self.sessions() as s:
            repo=ArchiveRepository(s)
            await repo.assert_schema()
            work=await repo.get(claim.kind,claim.pixiv_id)
            author=await s.get(Author,work.author_id if work else claim.author_id)
            return work,author.discovery_type if author else None

    async def _admit(self,kind,discovery):
        if await self.control.paused():raise Deferred('paused')
        try:self.mount.check()
        except ArchiveStorageError as exc:raise Deferred('mount_unavailable') from exc
        if discovery is None:raise V10Conflict('Missing author evidence')
        decision=await check_download(self.disk,self.mount.root,self.secondary_gate,work_type=kind,discovery_type=discovery)
        if not decision.allowed:raise Deferred(decision.reason)

    async def run_one(self,*,allow_primary_public=True):
        claim=await self.queue.claim()
        if claim is None:return None
        update(phase="local_check", pixiv_id=str(claim.pixiv_id), author_id=claim.author_id, work_type=claim.work_type)
        lost=False
        work,discovery=None,None
        async def guard():
            if lost or not await self.queue.renew(claim):
                raise PixivUnavailableError('Archive queue lease lost')
        async def heartbeat():
            nonlocal lost
            try:
                while True:
                    await asyncio.sleep(self.queue.lease_ms/3000)
                    if not await self.queue.renew(claim):
                        lost=True;return
            except Exception:
                lost=True
        hb=asyncio.create_task(heartbeat())
        async def defer(reason,*,failure=False,delay=None):
            result=await self.queue.defer(claim,delay_ms=delay or self.delay_ms,failure=failure,reason=reason)
            return WorkerResult('deferred' if result else 'lease_lost',reason)
        async def terminal(status,error_type,*,local):
            await self.ledger.failure(claim,status=status,error_type=error_type,local=local,guard=guard)
            return WorkerResult('recorded_failure' if await self.queue.finish(claim) else 'lease_lost',status)
        try:
            if claim.account_id!=self.account:
                # New deployment/account must never consume stale private jobs.
                await self.control.set_paused(True,reason='account_mismatch')
                return await defer('account_mismatch')
            if await self.control.paused():return await defer('paused')
            try:self.mount.check()
            except ArchiveStorageError:return await defer('mount_unavailable')
            work,discovery=await self._load(claim)
            if work: update(title=work.title)
            # A local complete archive is allowed even when image downloads are
            # gated. It never needs auth or remote requests for compression handoff.
            recheck=bool(claim.recheck or (work and work.status!='active'))
            if not claim.repair and await self.ledger.cooldown(claim,local=True):
                return WorkerResult('cooldown' if await self.queue.finish(claim) else 'lease_lost')
            if work is None or recheck:
                if not claim.manual_recheck and await self.ledger.cooldown(claim):
                    return WorkerResult('cooldown' if await self.queue.finish(claim) else 'lease_lost')
                await self._admit(work.type if work else claim.work_type,discovery)
            active_client=self.client
            active_account=self.account
            async def before_download(snapshot):
                # Metadata may change between discovery and consumption. Never
                # trust a stale category or creator to bypass the disk gate.
                await guard()
                if active_client is not self.client and (snapshot.work_type.value=='ugoira' or snapshot.novel_text_version_token is not None):
                    raise PrimaryArchiveRequired('Complex work requires primary archive')
                if positive_id(snapshot.author_id)!=(work.author_id if work else claim.author_id):
                    raise V10Conflict('Creator changed since discovery')
                if positive_id(await active_client.get_authenticated_user_id())!=active_account:
                    raise PixivAuthenticationError('Archive account mismatch')
                _,live_source=await self._load(claim)
                await self._admit(snapshot.work_type.value,live_source)
            await guard()
            if await self.control.paused():return await defer('paused')
            # New public work and positive automatic checks of active works
            # may use a helper. Manual/negative/repair checks remain primary.
            slot=None
            used_primary=True
            public_recheck=bool(work and work.status=='active' and recheck
                and not claim.manual_recheck and not claim.repair)
            fresh_public=work is None and not recheck and claim.public_confirmed
            helper_eligible=bool(self.auxiliary and self.auxiliary.slots and (fresh_public or public_recheck)
                    and (work.type if work else claim.work_type) in ('illust','manga','novel')
                    and not await self.ledger.unresolved(claim))
            if helper_eligible:
                slot=self.auxiliary.acquire()
                if slot is None and not allow_primary_public:
                    return await defer('primary_producing',delay=5000)
            if slot:
                active_client,active_account=slot.archive.client,slot.account_id
                update(phase="remote_detail", account_id=active_account)
                auth_failed=False
                try:
                    if positive_id(await active_client.get_authenticated_user_id())!=active_account:
                        raise PixivAuthenticationError('Auxiliary account mismatch')
                    result=await slot.archive.archive(claim.kind,claim.pixiv_id,recheck=public_recheck,before_download=before_download,claim_guard=guard,public_recheck=public_recheck)
                    used_primary=False
                except (PixivAuthError,PixivAuthenticationUnavailableError):
                    auth_failed=True
                    return await defer('auxiliary_authentication_unavailable')
                except (PrimaryArchiveRequired,PixivNotFoundError,PixivRestrictedError):
                    # No permission conclusion or rotating through other helpers.
                    # Primary alone can verify access for this work.
                    result=None
                finally:
                    self.auxiliary.release(slot,auth_failed=auth_failed)
            else:
                result=None
            if result is None:
                active_client,active_account=self.client,self.account
                update(phase="remote_detail" if work is None or recheck else "local_check", account_id=active_account if work is None or recheck else None)
                if work is None or recheck:
                    if positive_id(await active_client.get_authenticated_user_id())!=active_account:
                        raise PixivAuthenticationError('Primary account mismatch')
                result=await self.archive.archive(claim.kind,claim.pixiv_id,recheck=recheck,before_download=before_download,repair=claim.repair,claim_guard=guard)
            if result.outcome=='needs_repair':
                return await terminal('local_repair_required','MissingRegisteredFile',local=True)
            if result.outcome=='repair_version_changed':
                return await terminal('local_repair_required','RemoteVersionChanged',local=True)
            if result.outcome=='inline_images_deferred':
                return await terminal('local_repair_required','InlineImagesDeferred',local=True)
            if result.outcome not in ('already_archived','archived','updated','unchanged','repaired'):
                return await terminal('archive_failed','UnexpectedArchiveOutcome',local=True)
            await self.ledger.recovered(claim,remote=used_primary and result.outcome!='already_archived',guard=guard)
            return WorkerResult(result.outcome if await self.queue.finish(claim) else 'lease_lost')
        except Deferred as exc:
            return await defer(str(exc))
        except (PixivRemotePausedError,PixivRequestGateUnavailableError,PixivRateLimitedError):
            return await defer('remote_requests_paused')
        except PixivAuthenticationUnavailableError:
            return await defer('authentication_unavailable')
        except PixivAuthError:
            await self.control.set_paused(True,reason='authentication_failed')
            return await defer('authentication_failed')
        except (PixivNotFoundError,PixivRestrictedError) as exc:
            # Primary account was bound before the remote operation.
            return await terminal('suspected_missing' if isinstance(exc,PixivNotFoundError) else 'restricted',
                                  type(exc).__name__,local=False)
        except ArchiveStorageError as exc:
            # A mount or capacity change is admission failure, not corruption.
            try:self.mount.check()
            except ArchiveStorageError:return await defer('mount_unavailable')
            if discovery is not None:
                decision=self.disk.check(self.mount.root,work_type=work.type if work else claim.work_type,discovery_type=discovery)
                if not decision.allowed:return await defer(decision.reason)
            return await terminal('local_repair_required',type(exc).__name__,local=True)
        except Exception as exc:
            if lost:return WorkerResult('lease_lost')
            if is_retryable_archive_error(exc) or isinstance(exc,(OSError,V10Conflict)):
                if claim.attempts+1<self.max_attempts:
                    return await defer(type(exc).__name__,failure=True,delay=min(86_400_000,self.delay_ms*(2**claim.attempts)))
                return await terminal('retry_exhausted',type(exc).__name__,local=True)
            # Do not ack an unexpected exception until it is durable.
            return await terminal('archive_failed',type(exc).__name__,local=True)
        finally:
            hb.cancel()
            await asyncio.gather(hb,return_exceptions=True)
