"""Versioned Pixiv caching against the manually managed seven-table archive schema."""
from __future__ import annotations

from datetime import datetime, timezone
import asyncio
from pathlib import Path
import logging
import shutil

from sqlalchemy import delete, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.clients.base import PixivClient
from app.core.config import get_settings
from app.core.security import cache_read_allowed
from app.core.redis_lock import RenewingRedisLock
from app.core.maintenance import require_writes_allowed
from app.core.errors import (
    PixivAuthError, PixivAuthenticationUnavailableError, PixivAuthenticationError, PixivNotFoundError, PixivRemoteError,
    PixivRestrictedError, PixivUnavailableError, PrimaryArchiveRequired,
)
from app.models.work import (
    CurrentFile, PixivAsset, PixivVersion, PixivWork, Series, SeriesMember,
    Tag, WorkStatus, WorkTagRelation, WorkType,
    normalize_work_kind, work_identity,
)
from app.schemas.pixiv import (
    AssetResponse, HistoryResponse, RemoteSnapshot, VersionSummary, WorkResponse,
)
from app.storage.local_storage import LocalStorage
from app.services.resource_status import ResourceLedger, ResourceCooldown, scope_for
from app.services.archive_activity import record_archive

logger = logging.getLogger(__name__)
ILLUSTRATION_TYPES = (WorkType.ILLUST, WorkType.MANGA, WorkType.UGOIRA)


def utc_naive(dt: datetime | None) -> datetime | None:
    """MySQL DATETIME stores wall time without TZ; all values are UTC by convention."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone(timezone.utc).replace(tzinfo=None)


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def session_dialect(session) -> str | None:
    binding = session.get_bind() if hasattr(session, "get_bind") else None
    return binding.dialect.name if binding is not None else None


async def upsert_series_row(session: AsyncSession, values: dict, updates: dict) -> bool:
    """Insert or update a shared series atomically; retain the row lock to commit.

    On MySQL this also serializes concurrent member discovery for the same
    series. Callers must still use current reads for pre-existing snapshots.
    """
    dialect = session_dialect(session)
    if dialect in {"mysql", "mariadb"}:
        statement = mysql_insert(Series).values(**values)
        statement = statement.on_duplicate_key_update(**(updates or {"id": Series.id}))
    elif dialect == "sqlite":
        statement = sqlite_insert(Series).values(**values)
        statement = (statement.on_conflict_do_update(
            index_elements=["type", "id"], set_=updates
        ) if updates else statement.on_conflict_do_nothing(index_elements=["type", "id"]))
    else:
        return False
    await session.execute(statement)
    return True


class CacheService:
    def __init__(self, session: AsyncSession, client: PixivClient, redis_client=None):
        self.session = session
        self.client = client
        self.storage = LocalStorage()
        self.public_only = getattr(client, 'public_only', False) is True
        if self.public_only:
            self.storage.rate_limiter = client.rate_limiter
        self.settings = get_settings()
        self.resource_job: dict | None = None
        if redis_client is None:
            from app.core.redis_client import get_redis
            redis_client = get_redis()
        self.redis = redis_client

    async def get_illust(self, pixiv_id: int, refresh: bool = True, *, bookmark_if_missing: bool = False) -> WorkResponse:
        return await self._get(pixiv_id, WorkType.ILLUST, refresh, bookmark_if_missing=bookmark_if_missing)

    async def get_novel(self, pixiv_id: int, refresh: bool = True, *, bookmark_if_missing: bool = False) -> WorkResponse:
        return await self._get(pixiv_id, WorkType.NOVEL, refresh, bookmark_if_missing=bookmark_if_missing)

    async def get_history(self, pixiv_id: int, work_type: WorkType) -> HistoryResponse:
        work = await self._load(pixiv_id, work_type)
        if work is None:
            raise PixivNotFoundError("No local archive for this work")
        self._require_local_access(work)
        return HistoryResponse(
            pixiv_id=pixiv_id,
            type=work.work_type,
            current_version=work.current_version_no,
            versions=[self._version_summary(v) for v in sorted(work.versions, key=lambda v: v.version_no, reverse=True)],
        )

    async def get_version(self, pixiv_id: int, work_type: WorkType, version_no: int) -> WorkResponse:
        work = await self._load(pixiv_id, work_type)
        if work is None:
            raise PixivNotFoundError("No local archive for this work")
        self._require_local_access(work)
        version = next((v for v in work.versions if v.version_no == version_no), None)
        if version is None:
            raise PixivNotFoundError("Archived version does not exist")
        return self._to_response(work, "local-history", version)

    async def _get(self, pixiv_id: int, work_type: WorkType, refresh: bool, bypass_ttl: bool = False, bookmark_if_missing: bool = False) -> WorkResponse:
        work_kind, work_id = work_identity(work_type, pixiv_id)
        work = await self._load(pixiv_id, work_type)
        if self.public_only and (work is not None or bookmark_if_missing):
            raise PrimaryArchiveRequired('Existing work or account-bound operation')
        if work and not refresh:
            self._require_local_access(work)
            return self._to_response(work, "local")
        if (work and not bypass_ttl and cache_read_allowed(work.status.value)
                and work.last_checked_at is not None and self.settings.remote_check_ttl_seconds > 0):
            if (now_utc() - utc_naive(work.last_checked_at)).total_seconds() < self.settings.remote_check_ttl_seconds:
                return self._to_response(work, "local-recently-validated")

        # End the optimistic read before waiting for the distributed lock.
        # MySQL REPEATABLE READ would otherwise retain a snapshot from before
        # another writer committed, including when checking orphan ownership.
        await self.session.rollback()
        await require_writes_allowed(self.redis)
        lock = RenewingRedisLock(
            self.redis,
            f"{self.settings.cache_lock_prefix}{work_kind}:{work_id}",
            ttl_seconds=self.settings.lock_ttl_seconds,
            wait_seconds=self.settings.lock_wait_seconds,
        )
        if not await lock.acquire():
            work = await self._load(pixiv_id, work_type)
            if self.public_only and work is not None:
                raise PrimaryArchiveRequired('Existing work requires primary validation')
            if work:
                self._require_local_access(work)
                return self._to_response(work, "local-lock-timeout")
            raise PixivUnavailableError("Cache lock could not be acquired")

        try:
            # Close the race where maintenance begins after the first check but
            # before this request acquires its per-work lock.
            await require_writes_allowed(self.redis)
            work = await self._load(pixiv_id, work_type)
            if self.public_only and (work is not None or bookmark_if_missing):
                raise PrimaryArchiveRequired('Work was archived concurrently or is account-bound')
            if work and not refresh:
                self._require_local_access(work)
                return self._to_response(work, "local")
            ledger = ResourceLedger(self.session) if self.settings.resource_status_enabled else None
            scope = scope_for(self.client) if ledger else None
            if (ledger and self.resource_job is not None and self.resource_job.get("priority") != "manual"
                    and self.resource_job.get("resource_recheck") != "1"):
                if await ledger.cooldown_until(work_kind, work_id, scope):
                    raise ResourceCooldown("Account-scoped resource check is not due")
            try:
                if work is None and bookmark_if_missing:
                    # User-requested archives only: automatic author/source scans
                    # must never silently bookmark the entire remote library.
                    # Do this before fetching novel text or downloading media.
                    await self.client.ensure_bookmarked(
                        pixiv_id, work_type,
                        restrict=self.settings.pixiv_auto_bookmark_restrict,
                    )
                    lock.ensure_alive()
                snapshot = await self._remote_snapshot(pixiv_id, work_type)
                if work_identity(snapshot.work_type, snapshot.pixiv_id) != (work_kind, work_id):
                    raise ValueError("Remote work identity does not match the requested work")
            except (PixivNotFoundError, PixivRestrictedError) as exc:
                if ledger:
                    job = self.resource_job or {}
                    await ledger.failure(work_kind, work_id, scope_for(self.client), exc, metadata={
                        "title": job.get("display_title"),
                        "author_id": job.get("display_author_id"),
                        "author_name": job.get("display_author_name"),
                        "source_ids": job.get("source_ids") or [],
                    })
                await self._mark_remote_status(work,
                    WorkStatus.DELETED if isinstance(exc, PixivNotFoundError) else WorkStatus.RESTRICTED,
                    str(exc))
                if ledger and (work is None or self.public_only):
                    await self.session.commit()
                raise
            except (PixivAuthenticationUnavailableError, PixivAuthenticationError):
                raise
            except PixivAuthError as exc:
                await self._mark_remote_status(work, WorkStatus.AUTH_REQUIRED, str(exc))
                raise
            except PixivUnavailableError as exc:
                await self._mark_remote_status(work, WorkStatus.UNAVAILABLE, str(exc))
                if work and cache_read_allowed(work.status.value) and self.settings.serve_stale_on_remote_unavailable:
                    return self._to_response(work, "local-stale-remote-unavailable")
                raise
            except PixivRemoteError as exc:
                await self._mark_remote_status(work, WorkStatus.ERROR, str(exc))
                if work and cache_read_allowed(work.status.value) and self.settings.serve_stale_on_remote_unavailable:
                    return self._to_response(work, "local-stale-remote-error")
                raise

            lock.ensure_alive()
            if snapshot.work_type == WorkType.MANGA and not snapshot.series_id:
                # 已通过系列接口发现的成员不依赖漫画作品详情页二次成功识别。
                relation = (
                    await self.session.execute(
                        select(SeriesMember).where(
                            SeriesMember.work_id == str(pixiv_id),
                            SeriesMember.series_type == "manga",
                        ).limit(1)
                    )
                ).scalar_one_or_none()
                if relation is not None:
                    snapshot.series_id = relation.series_id
                    snapshot.series_order = relation.series_order
                    snapshot.metadata["series"] = {
                        "id": relation.series_id,
                        "order": relation.series_order,
                    }
            token_unchanged = bool(
                work and work.version_token == snapshot.version_token
            )
            binary_unchanged = True
            if (
                token_unchanged
                and self.settings.pixiv_deep_image_check
                and snapshot.work_type in (WorkType.ILLUST, WorkType.MANGA)
            ):
                current_version = next(
                    (
                        version
                        for version in work.versions
                        if version.version_no == work.current_version_no
                    ),
                    None,
                )
                try:
                    binary_unchanged = bool(
                        current_version
                        and await self.storage.remote_images_match(
                            snapshot, current_version.assets
                        )
                    )
                except PixivUnavailableError as exc:
                    await self._mark_remote_status(
                        work, WorkStatus.UNAVAILABLE, str(exc)
                    )
                    if cache_read_allowed(work.status.value) and self.settings.serve_stale_on_remote_unavailable:
                        return self._to_response(
                            work, "local-stale-deep-check-unavailable"
                        )
                    raise

            async def validated():
                if ledger:
                    await ledger.recovered(work_kind, work_id, scope_for(self.client), archived=True)
                # 系列关系可能调整但作品内容指纹不变；不能因此漏掉关联更新。
                await self._sync_series(snapshot)
                if snapshot.series_id is not None or snapshot.work_type == WorkType.NOVEL:
                    work.series_id = snapshot.series_id
                    work.series_type = (
                        "novel" if snapshot.work_type == WorkType.NOVEL else "manga"
                    ) if snapshot.series_id else None
                    work.series_order = snapshot.series_order
                work.status = WorkStatus.ACTIVE
                work.status_reason = None
                # Metadata can change independently of the content fingerprint.
                work.x_restrict = snapshot.x_restrict
                work.is_ai = snapshot.is_ai
                work.author_id = str(snapshot.author_id or 0)
                work.author_name = (snapshot.author_name or "")[:128]
                work.metadata_json = snapshot.metadata
                work.last_checked_at = now_utc()
                lock.ensure_alive()
                await self.session.commit()
                validated_work = await self._load(pixiv_id, work_type)
                return self._to_response(validated_work, "local-validated")

            def preserve_inline_assets():
                # An unavailable optional image must not downgrade an otherwise
                # unchanged archived novel. Retry on a later refresh.
                if not work or not snapshot.novel_text_version_token:
                    return False
                old = work.metadata_json or {}
                old_names = set(old.get("archive_novel_image_names") or [])
                new_names = set(snapshot.metadata.get("archive_novel_image_names") or [])
                if (old.get("archive_novel_text_token") == snapshot.novel_text_version_token
                        and old_names - new_names and work.status == WorkStatus.ACTIVE):
                    snapshot.metadata["archive_novel_image_names"] = sorted(old_names)
                    return True
                return False

            if (token_unchanged and binary_unchanged) or preserve_inline_assets():
                return await validated()

            if token_unchanged and not binary_unchanged:
                logger.info(
                    "remote_image_bytes_changed",
                    extra={"pixiv_id": pixiv_id, "work_type": snapshot.work_type.value},
                )

            new_no = 1 if work is None else work.current_version_no + 1
            storage_path = ""
            committed = False
            commit_started = False
            try:
                # Store files in immutable per-version directories. work_files
                # is merely a DB pointer to current paths, never a file move.
                target = self.storage.version_dir(snapshot.work_type, pixiv_id, new_no)
                if target.exists():
                    registered = (await self.session.execute(
                        select(PixivVersion.id).where(
                            PixivVersion.work_kind == work_kind,
                            PixivVersion.work_id == str(pixiv_id),
                            PixivVersion.version_no == new_no,
                        )
                    )).scalar_one_or_none()
                    if registered is not None:
                        raise PixivUnavailableError("Archive version already committed; retry with a fresh transaction")
                    lock.ensure_alive()
                    self.storage.quarantine_uncommitted_version(snapshot.work_type, pixiv_id, new_no)
                storage_path, assets = await self.storage.materialize(snapshot, new_no)
                if snapshot.novel_text_version_token and work and (
                        work.version_token == snapshot.version_token or preserve_inline_assets()):
                    lock.ensure_alive()
                    shutil.rmtree(Path(storage_path))
                    storage_path = ""
                    return await validated()
                now = now_utc()
                meta = snapshot.metadata
                # Series must exist BEFORE any pending work can autoflush.
                await self._sync_series(snapshot)
                if work is None:
                    work = PixivWork(work_kind=work_kind, id=work_id, work_type=snapshot.work_type)
                    self.session.add(work)
                work.status = WorkStatus.ACTIVE
                work.status_reason = None
                work.work_type = snapshot.work_type
                work.title = snapshot.title[:255]
                work.caption = snapshot.caption
                work.author_id = str(snapshot.author_id or 0)
                work.author_name = (snapshot.author_name or "")[:128]
                work.page_count = (
                    len(snapshot.ugoira_frames)
                    if snapshot.work_type == WorkType.UGOIRA
                    else (max(1, len(snapshot.assets)) if snapshot.work_type != WorkType.NOVEL else 1)
                )
                work.x_restrict = snapshot.x_restrict
                work.is_ai = snapshot.is_ai
                work.series_id = snapshot.series_id
                work.series_type = (
                    "novel" if snapshot.work_type == WorkType.NOVEL else "manga"
                ) if snapshot.series_id else None
                work.series_order = snapshot.series_order
                work.remote_created_at = utc_naive(snapshot.created_at)
                work.remote_updated_at = utc_naive(snapshot.updated_at)
                work.novel_content = snapshot.text_content if snapshot.work_type == WorkType.NOVEL else None
                work.metadata_json = meta
                work.version_token = snapshot.version_token
                work.current_version_no = new_no
                work.last_checked_at = now
                if new_no == 1:
                    work.cached_at = now
                await self.session.flush()

                version = PixivVersion(
                    work_kind=work_kind, work_id=work_id, version_no=new_no,
                    version_token=snapshot.version_token, title=snapshot.title[:255],
                    caption=snapshot.caption, tags_snapshot=snapshot.tags,
                    remote_updated_at=utc_naive(snapshot.updated_at),
                    novel_content=snapshot.text_content if snapshot.work_type == WorkType.NOVEL else None,
                    metadata_json=meta, storage_path=storage_path, created_at=now,
                )
                self.session.add(version)
                await self.session.flush()
                for item in assets:
                    self.session.add(PixivAsset(
                        version_id=version.id, page_index=item["page_index"],
                        file_type=item.get("file_type", "novel_txt" if snapshot.work_type == WorkType.NOVEL else "image"),
                        local_path=item["local_path"], sha256=item["sha256"],
                        size_bytes=item["size_bytes"], remote_url=item["remote_url"],
                    ))

                await self.session.execute(delete(CurrentFile).where(
                    CurrentFile.work_kind == work_kind, CurrentFile.work_id == work_id))
                for item in assets:
                    self.session.add(CurrentFile(
                        work_kind=work_kind, work_id=work_id, page_index=item["page_index"],
                        file_type=item.get("file_type", "novel_txt" if snapshot.work_type == WorkType.NOVEL else "image"),
                        local_path=item["local_path"], sha256=item["sha256"],
                        size_bytes=item["size_bytes"],
                    ))
                await self._sync_tags(work_id, snapshot.tags, work_kind=work_kind)
                if ledger:
                    await ledger.recovered(work_kind, work_id, scope_for(self.client), archived=True)
                lock.ensure_alive()
                history_id = int(version.id)
                commit_started = True
                await self.session.commit()
                committed = True
                await record_archive(self.redis, history_id=history_id,
                    kind=snapshot.work_type.value, version_no=new_no, assets=assets)
            except asyncio.CancelledError:
                # Cancellation during COMMIT can leave its outcome uncertain.
                # Preserve materialized files; the next locked attempt checks DB
                # ownership before quarantining an uncommitted version.
                await self.session.rollback()
                raise
            except Exception:
                if not committed:
                    await self.session.rollback()
                    if storage_path and not commit_started:
                        shutil.rmtree(Path(storage_path), ignore_errors=True)
                raise
            work = await self._load(pixiv_id, work_type)
            source = "remote-created" if new_no == 1 else "remote-updated"
            logger.info("cache_materialized", extra={"pixiv_id": pixiv_id, "work_type": snapshot.work_type.value, "version": new_no, "source": source})
            return self._to_response(work, source)
        except BaseException:
            # Also cover failures in the metadata-only update and remote-status
            # commit paths. Release DB row locks before releasing the work lease.
            await self.session.rollback()
            raise
        finally:
            await lock.release()

    async def _sync_series(self, snapshot: RemoteSnapshot) -> None:
        if not snapshot.series_id:
            return
        series_info = snapshot.metadata.get("series") or {}
        if not isinstance(series_info, dict):
            series_info = {}
        series_type = "novel" if snapshot.work_type == WorkType.NOVEL else "manga"
        values = {
            "id": snapshot.series_id, "type": series_type,
            "title": str(series_info.get("title") or snapshot.title)[:255],
            "author_id": str(snapshot.author_id or 0),
            "author_name": (snapshot.author_name or "")[:128],
        }
        updates = {}
        if series_info.get("title"):
            updates["title"] = values["title"]
        if series_info.get("caption") is not None:
            updates["caption"] = series_info["caption"]
        if snapshot.author_id:
            updates["author_id"] = values["author_id"]
        if snapshot.author_name:
            updates["author_name"] = values["author_name"]
        if series_info.get("published_total") is not None:
            updates["published_total"] = int(series_info["published_total"])
        if await upsert_series_row(self.session, {**values, **updates}, updates):
            return
        series = await self.session.get(Series, {"type": series_type, "id": snapshot.series_id})
        if series is None:
            series = Series(
                id=snapshot.series_id, type=series_type,
                title=(series_info.get("title") or snapshot.title)[:255],
                author_id=str(snapshot.author_id or 0),
                author_name=(snapshot.author_name or "")[:128],
            )
            self.session.add(series)
            await self.session.flush()
        else:
            # Existing series metadata can change without adding a new work.
            if series_info.get("title"):
                series.title = str(series_info["title"])[:255]
            if series_info.get("caption") is not None:
                series.caption = series_info["caption"]
            if snapshot.author_id:
                series.author_id = str(snapshot.author_id)
            if snapshot.author_name:
                series.author_name = snapshot.author_name[:128]
            if series_info.get("published_total") is not None:
                series.published_total = int(series_info["published_total"])

    async def _sync_tags(self, work_id: str, tags: list[dict], *, work_kind: str) -> None:
        work_kind = normalize_work_kind(work_kind)
        await self.session.execute(delete(WorkTagRelation).where(
            WorkTagRelation.work_kind == work_kind, WorkTagRelation.work_id == work_id))
        if not tags:
            return
        # A consistent lock acquisition order reduces deadlocks when works share tags.
        # Preserve the existing translation of an already registered tag.
        names: dict[str, str | None] = {}
        for tag in tags:
            name = str(tag.get("name") or "").strip()[:128]
            if name and name not in names:
                names[name] = str(tag["translated_name"])[:128] if tag.get("translated_name") else None
        tag_ids: set[int] = set()
        dialect = session_dialect(self.session)
        for name in sorted(names):
            query = select(Tag.id).where(Tag.name == name)
            tag_id = (await self.session.execute(query)).scalar_one_or_none()
            if tag_id is None:
                values = {"name": name, "translated_name": names[name]}
                if dialect in {"mysql", "mariadb"}:
                    statement = mysql_insert(Tag).values(**values)
                    await self.session.execute(statement.on_duplicate_key_update(id=Tag.id))
                    # MySQL REPEATABLE READ's old consistent snapshot can still
                    # miss another transaction's just-committed tag. A locking
                    # current read resolves the actual ID using DB collation.
                    tag_id = (await self.session.execute(query.with_for_update())).scalar_one()
                elif dialect == "sqlite":
                    statement = sqlite_insert(Tag).values(**values).on_conflict_do_nothing(
                        index_elements=["name"])
                    await self.session.execute(statement)
                    tag_id = (await self.session.execute(query)).scalar_one()
                else:
                    record = Tag(**values)
                    self.session.add(record)
                    await self.session.flush()
                    tag_id = record.id
            # Collation-equivalent spellings share the same database ID.
            tag_ids.add(int(tag_id))

        if tag_ids:
            values = [{"work_kind": work_kind, "work_id": work_id, "tag_id": tag_id}
                      for tag_id in sorted(tag_ids)]
            dialect = self.session.get_bind().dialect.name
            if dialect in {"mysql", "mariadb"}:
                statement = mysql_insert(WorkTagRelation).values(values)
                statement = statement.on_duplicate_key_update(tag_id=statement.inserted.tag_id)
            elif dialect == "sqlite":
                statement = sqlite_insert(WorkTagRelation).values(values).on_conflict_do_nothing(
                    index_elements=["work_kind", "work_id", "tag_id"],
                )
            else:
                for value in values:
                    self.session.add(WorkTagRelation(**value))
                return
            await self.session.execute(statement)

    async def _mark_remote_status(self, work: PixivWork | None, status: WorkStatus, reason: str) -> None:
        if work is None or self.public_only:
            return
        if status in (WorkStatus.UNAVAILABLE, WorkStatus.ERROR) and not cache_read_allowed(work.status.value):
            # A timeout is not evidence that previous access revocation was lifted.
            return
        work.status = status
        work.status_reason = reason[:1000]
        work.last_checked_at = now_utc()
        await self.session.commit()

    async def _remote_snapshot(self, pixiv_id: int, work_type: WorkType) -> RemoteSnapshot:
        if normalize_work_kind(work_type) == "novel":
            return await self.client.get_novel_snapshot(pixiv_id)
        return await self.client.get_illust_snapshot(pixiv_id)

    async def _load(self, pixiv_id: int, work_type: WorkType) -> PixivWork | None:
        work_kind, work_id = work_identity(work_type, pixiv_id)
        stmt = (select(PixivWork)
                .where(PixivWork.work_kind == work_kind, PixivWork.id == work_id)
                .options(selectinload(PixivWork.versions).selectinload(PixivVersion.assets))
                .execution_options(populate_existing=True))
        return (await self.session.execute(stmt)).scalar_one_or_none()

    def _to_response(self, work: PixivWork, source: str, selected_version: PixivVersion | None = None) -> WorkResponse:
        version = selected_version or next(v for v in work.versions if v.version_no == work.current_version_no)
        assets = [
            AssetResponse(page_index=a.page_index, file_type=a.file_type,
                          local_path=self._public_path(a.local_path),
                          sha256=a.sha256 or "", size_bytes=a.size_bytes)
            for a in sorted(version.assets, key=lambda a: a.page_index)
        ]
        return WorkResponse(
            pixiv_id=work.pixiv_id, type=work.work_type, status=work.status,
            status_reason=work.status_reason, title=version.title,
            author_id=int(work.author_id) if work.author_id.isdigit() else None,
            author_name=work.author_name, remote_created_at=work.remote_created_at,
            remote_updated_at=version.remote_updated_at, version=version.version_no,
            version_token=version.version_token, cached_at=work.cached_at,
            last_checked_at=work.last_checked_at or work.cached_at,
            source=source, assets=assets,
            novel_text_path=(assets[0].local_path if work.work_type == WorkType.NOVEL and assets else None),
        )

    def _version_summary(self, version: PixivVersion) -> VersionSummary:
        return VersionSummary(
            version=version.version_no, version_token=version.version_token,
            remote_updated_at=version.remote_updated_at, created_at=version.created_at,
            assets=[
                AssetResponse(page_index=a.page_index, file_type=a.file_type,
                              local_path=self._public_path(a.local_path),
                              sha256=a.sha256 or "", size_bytes=a.size_bytes)
                for a in sorted(version.assets, key=lambda a: a.page_index)
            ],
        )

    def _public_path(self, path: str) -> str:
        relative = Path(path).resolve().relative_to(self.settings.storage_root.resolve())
        return f"/media/{relative.as_posix()}"

    @staticmethod
    def _require_local_access(work: PixivWork) -> None:
        if not cache_read_allowed(work.status.value):
            if work.status == WorkStatus.DELETED:
                raise PixivNotFoundError("Remote work is no longer accessible")
            if work.status == WorkStatus.AUTH_REQUIRED:
                raise PixivAuthError("Remote authorization requires renewal")
            raise PixivRestrictedError("Remote work is restricted")
