"""V10 archive orchestration; injected dependencies, no implicit deployment.

Existing archives are a local-only fast path. Remote recheck is explicit and
primary-account confirmation for negative results; explicitly public positive checks may use a helper. A committed immutable version
is never overwritten to repair missing files. Uncertain publishes are left
for reconciliation; do not delete or quarantine them automatically.
"""
from __future__ import annotations

import asyncio
import hashlib
import fcntl
import os
import logging
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from app.core.errors import (
    ArchiveStorageError, PixivNotFoundError, PixivRestrictedError,
    PixivUnavailableError, PrimaryArchiveRequired,
)
from app.core.redis_lock import RenewingRedisLock
from app.repositories.v10_archive import ArchiveRepository, RegisteredFile, namespace, V10Conflict
from app.storage.transparent_storage import Asset
from app.storage.v10_writer_guard import bind_writer, get_current_writer
from app.services.v10_repair import RepairService
from app.services.v10_monitor import update

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ArchiveResult:
    outcome: str
    work_id: int
    version_id: int
    version_no: int
    status: str
    compression_queued: int = 0
    compression_deferred: bool = False


class ArchiveService:
    def __init__(self, sessions, redis, client, materializer, storage, compression,
                 *, primary: bool, deep_image_check=False):
        if primary and getattr(client, 'public_only', False):
            raise ValueError('Public-only client cannot be primary')
        self.sessions = sessions
        self.redis = redis
        self.client = client
        self.materializer = materializer
        self.storage = storage
        self.compression = compression
        self.primary = primary
        self.deep_image_check = deep_image_check
        self.repair_service=RepairService(storage,materializer)

    async def _guard(self, lease):
        self.storage._check_mount()
        writer=get_current_writer()
        if writer is not None and writer.lease is lease:
            await writer.verify()
            return
        lease.ensure_alive()
        if not await lease.lock.owned():
            raise PixivUnavailableError('Archive lease no longer owned')
        lease.ensure_alive()

    async def _load(self, kind, pixiv_id):
        async with self.sessions() as session:
            repo = ArchiveRepository(session)
            await repo.assert_schema()
            work = await repo.get(kind, pixiv_id)
            if work is None:
                return None, None, []
            version = await repo.current(work)
            return work, version, await repo.files(version.id)

    def _assets(self, version, files):
        path = Path(version.storage_path)
        relative = path.relative_to(self.storage.root)
        historical_type = relative.parts[0]
        count = sum(f.file_type == 'image' for f in files)
        return [Asset(path, f.file_path, f.file_hash, f.file_size, historical_type,
                      f.file_type, f.page_index, count) for f in files]

    async def _available(self, work, version, files):
        types = [f.file_type for f in files]
        if work.type == "novel" and types.count("novel_txt") != 1:
            return False
        if work.type in ("illust", "manga") and (
                {f.page_index for f in files if f.file_type == "image"} != set(range(work.page_count))
                or work.page_count <= 0):
            return False
        if work.type == "ugoira" and not {"ugoira_zip", "ugoira_meta"}.issubset(types):
            return False
        try:
            assets = self._assets(version, files)
        except (ValueError, IndexError):
            return False
        return await asyncio.to_thread(self.storage.available, assets)

    async def _result(self, outcome, work, version, *, queue=False, status=None):
        queued, deferred = 0, False
        if queue:
            try:
                queued = await self.compression.enqueue_version(version.id)
            except Exception:
                # A Redis outage does not retroactively fail a committed archive.
                # The independent keyset backfill recovers missed jobs.
                deferred = True
                logger.warning('v10_compression_enqueue_failed', extra={'version_id': version.id})
        return ArchiveResult(outcome, work.id, version.id, version.version_num,
                             status or work.status, queued, deferred)

    @staticmethod
    def _image_names(files):
        return {f.file_path for f in files if f.file_type == 'image'}

    async def _mark_validated(self, lease, snapshot, work, version, *, outcome='unchanged'):
        async with self.sessions() as session:
            repo = ArchiveRepository(session)
            await repo.mark_validated(snapshot, expected_version=work.current_version_no)
            await self._guard(lease)
            await session.commit()
        return await self._result(outcome, work, version, queue=True, status='active')

    async def archive(self, kind, pixiv_id, *, recheck=False, before_download=None, repair=False, claim_guard=None, public_recheck=False):
        if public_recheck and (self.primary or not recheck or repair or before_download is None or not getattr(self.client,'public_only',False)):
            raise PrimaryArchiveRequired('Public recheck requires guarded auxiliary client')
        if repair and (not recheck or not self.primary):
            raise PrimaryArchiveRequired("Repair requires explicit primary recheck")
        kind = namespace(kind)
        pixiv_id = int(pixiv_id)
        if pixiv_id <= 0:
            raise ValueError('Expected positive Pixiv identity')
        self.storage._check_mount()
        lease = RenewingRedisLock(self.redis, f'pixiv:v10:archive:{kind}:{pixiv_id}',
                                  ttl_seconds=120, wait_seconds=2)
        if not await lease.acquire():
            raise PixivUnavailableError('Archive already running')
        fd = None
        try:
            # Bounded set of filesystem locks independent of Redis TTL.
            # V10 writers sharing the same local archive cannot overlap even
            # after a stalled network connection or expired Redis lease.
            self.storage._check_mount()
            directory = self.storage.root / '.v10-archive-locks'
            directory.mkdir(exist_ok=True)
            if directory.resolve() != directory:
                raise ArchiveStorageError('Unsafe archive lock directory')
            stripe = hashlib.sha256(f'{kind}:{pixiv_id}'.encode()).hexdigest()[:3]
            fd = os.open(directory / stripe, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise PixivUnavailableError('Archive writer busy') from exc
            with bind_writer(lease, claim_guard):
                return await self._archive(lease, kind, pixiv_id, recheck=recheck, before_download=before_download,repair=repair,public_recheck=public_recheck)
        finally:
            if fd is not None:
                os.close(fd)
            await lease.release()

    async def _quarantine_candidate(self, lease, snapshot, work, number):
        """Only candidates created by this call, before any commit attempt."""
        async with self.sessions() as session:
            repo = ArchiveRepository(session)
            current = await repo.get(snapshot.work_type, snapshot.pixiv_id, lock=True)
            if (current is None or current.id != work.id
                    or current.current_version_no != work.current_version_no
                    or await repo.version(current.id, number) is not None):
                raise V10Conflict('Candidate ownership cannot be established')
            await self._guard(lease)
            self.materializer.quarantine_uncommitted_version(snapshot.work_type, snapshot.pixiv_id, number)

    async def _archive(self, lease, kind, pixiv_id, *, recheck, before_download, repair=False, public_recheck=False):
        work, version, files = await self._load(kind, pixiv_id)
        damaged=[]
        if work:
            # Do not reactivate previously restricted resources based on local files.
            if not recheck and work.status != 'active':
                return await self._result('status_requires_recheck', work, version)
            if recheck and not self.primary and (not public_recheck or work.status!='active'):
                raise PrimaryArchiveRequired('Existing work requires primary recheck')
            available = await self._available(work, version, files)
            if repair:
                damaged=await self.repair_service.inspect(self._assets(version,files))
                if not available and not damaged:
                    return await self._result('needs_repair', work, version)
            elif not available:
                return await self._result('needs_repair', work, version)
            if not recheck:
                return await self._result('already_archived', work, version, queue=True)

        await self._guard(lease)
        update(phase="remote_detail")
        try:
            snapshot = await (self.client.get_novel_snapshot(pixiv_id) if kind == 'novel'
                              else self.client.get_illust_snapshot(pixiv_id))
        except (PixivNotFoundError, PixivRestrictedError) as exc:
            if work and self.primary:
                async with self.sessions() as session:
                    await ArchiveRepository(session).mark_status(
                        kind, pixiv_id, expected_version=work.current_version_no,
                        status='deleted' if isinstance(exc, PixivNotFoundError) else 'private',
                        reason=type(exc).__name__)
                    await self._guard(lease)
                    await session.commit()
            raise
        update(title=snapshot.title, work_type=snapshot.work_type.value, page_total=len(snapshot.assets), page_done=0)
        if namespace(snapshot.work_type) != kind or snapshot.pixiv_id != pixiv_id:
            raise ValueError('Remote identity mismatch')

        # A positive public detail must pass account, author, admission and
        # complex-work guards even when it matches the current version exactly.
        if public_recheck:
            await before_download(snapshot)
            await self._guard(lease)
        if repair and work:
            if (snapshot.version_token!=version.version_token or snapshot.work_type.value!=work.type
                    or str(snapshot.author_id)!=work.author_id):
                return await self._result('repair_version_changed',work,version)
            if not damaged:
                return await self._mark_validated(lease,snapshot,work,version,outcome='repaired')
            original_signature=[(f.id,f.file_path,f.file_hash,f.file_size,f.file_type,f.page_index) for f in files]
            async def guard_repair():
                await self._guard(lease)
                current,registered,current_files=await self._load(kind,pixiv_id)
                if (current is None or current.id!=work.id or registered.id!=version.id
                        or registered.storage_path!=version.storage_path or current.status!=work.status
                        or [(f.id,f.file_path,f.file_hash,f.file_size,f.file_type,f.page_index) for f in current_files]!=original_signature):
                    raise V10Conflict('Repair registration changed')
                if before_download is not None:await before_download(snapshot)
                await self._guard(lease)
            await self.repair_service.apply(snapshot,damaged,guard_repair)
            if not await self._available(work,version,files):
                return await self._result('needs_repair',work,version)
            return await self._mark_validated(lease,snapshot,work,version,outcome='repaired')
        previous_images = self._image_names(files)
        if work and kind == 'novel':
            # Missing remote inline references may mean a transient lookup
            # failure, not removal. Conservatively defer any partial downgrade.
            if previous_images - {a.filename for a in snapshot.assets}:
                return await self._result('inline_images_deferred', work, version)
        if work and snapshot.version_token == version.version_token and snapshot.work_type.value == work.type:
            unchanged = True
            if self.deep_image_check and work.type in ('illust', 'manga'):
                unchanged = await self.materializer.remote_images_match(
                    snapshot, [SimpleNamespace(page_index=f.page_index, file_type=f.file_type,
                                               sha256=f.file_hash) for f in files])
            if unchanged:
                return await self._mark_validated(lease, snapshot, work, version)

        number = work.current_version_no + 1 if work else 1
        target = self.materializer.version_dir(snapshot.work_type, pixiv_id, number)
        if target.resolve() != target or not target.is_relative_to(self.storage.root):
            raise ArchiveStorageError('Unsafe archive publish path')
        # An unregistered directory might be a previous commit with unknown
        # outcome or another writer after lease loss. Never auto-delete it.
        if target.exists() or target.is_symlink():
            raise ArchiveStorageError('Unreconciled version directory exists')
        if before_download is not None:
            await before_download(snapshot)
        await self._guard(lease)
        update(phase="materializing", version_no=number)
        folder, materialized = await self.materializer.materialize(snapshot, number)
        update(phase="registering")
        if Path(folder) != target:
            raise ArchiveStorageError('Materializer returned an unexpected path')
        registered = [RegisteredFile.from_materialized(target, row) for row in materialized]
        expected_pages = {a.page_index for a in snapshot.assets}
        actual_pages = {f.page_index for f in registered if f.file_type == 'image'}
        if kind == 'novel' and previous_images - self._image_names(registered):
            # Keep candidate under quarantine, not in the next version slot.
            await self._quarantine_candidate(lease, snapshot, work, number)
            return await self._result('inline_images_deferred', work, version)
        if snapshot.work_type.value in ('illust', 'manga') and (not expected_pages or expected_pages != actual_pages):
            raise ArchiveStorageError('Incomplete image version')
        if work and kind == 'novel' and snapshot.version_token == version.version_token:
            await self._quarantine_candidate(lease, snapshot, work, number)
            return await self._mark_validated(lease, snapshot, work, version)
        await self._guard(lease)
        async with self.sessions() as session:
            repo = ArchiveRepository(session)
            new_work, new_version = await repo.register_version(
                snapshot, expected_version=work.current_version_no if work else None,
                storage_path=str(target), files=registered)
            # Scalar IDs/status survive a session factory with expire_on_commit.
            saved_work = SimpleNamespace(id=new_work.id, status=new_work.status)
            saved_version = SimpleNamespace(id=new_version.id, version_num=new_version.version_num)
            await self._guard(lease)
            await session.commit()
        return await self._result('updated' if work else 'archived', saved_work, saved_version, queue=True)
