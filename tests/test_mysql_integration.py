"""Integration tests run ONLY against disposable CI MySQL+Redis after manual DDL."""
from pathlib import Path
import uuid
import pytest
from sqlalchemy import delete, func, select, text

from app.clients.base import PixivClient
from app.core.config import get_settings
from app.core.redis_client import close_redis, get_redis
from app.db.session import SessionLocal
from app.models.work import CurrentFile, PixivVersion, PixivWork, Series, SyncRestrict, SyncSource, SyncSourceType, Tag, WorkSource, WorkStatus, WorkTagRelation, WorkType
from app.schemas.pixiv import RemoteSnapshot
from app.services.cache_service import CacheService


class FakePixiv(PixivClient):
    def __init__(self):
        self.version = 1
        self.calls = 0

    async def get_novel_snapshot(self, pixiv_id):
        self.calls += 1
        return RemoteSnapshot(
            pixiv_id=pixiv_id, work_type=WorkType.NOVEL,
            title=f"title-v{self.version}", text_content=f"novel-v{self.version}",
            version_token=f"{self.version:064x}",
            metadata={"title": f"title-v{self.version}"},
        )

    async def get_illust_snapshot(self, pixiv_id):
        raise AssertionError("unexpected illust call")


@pytest.mark.asyncio(loop_scope="module")
async def test_mysql_redis_cache_lifecycle(tmp_path: Path):
    settings = get_settings()
    old_root, old_ttl = settings.storage_root, settings.remote_check_ttl_seconds
    settings.storage_root, settings.remote_check_ttl_seconds = tmp_path, 0
    pixiv = FakePixiv()
    work_id = 987651234
    try:
        async with SessionLocal() as session:
            await session.execute(delete(PixivWork).where(PixivWork.id == str(work_id)))
            await session.commit()
            service = CacheService(session, pixiv, redis_client=get_redis())
            v1 = await service.get_novel(work_id)
            assert v1.version == 1 and v1.source == "remote-created"
            assert v1.assets[0].local_path.endswith("/novel.txt")
            local = await service.get_novel(work_id, refresh=False)
            assert local.version == 1 and pixiv.calls == 1
            unchanged = await service.get_novel(work_id)
            assert unchanged.version == 1 and unchanged.source == "local-validated"
            pixiv.version = 2
            v2 = await service.get_novel(work_id)
            assert v2.version == 2 and v2.title == "title-v2"
            history = await service.get_history(work_id, WorkType.NOVEL)
            assert [v.version for v in history.versions] == [2, 1]
            old = await service.get_version(work_id, WorkType.NOVEL, 1)
            assert old.title == "title-v1"
            assert (tmp_path / f"novel/{work_id}/versions/1/novel.txt").read_text() == "novel-v1"
            assert (tmp_path / f"novel/{work_id}/versions/2/novel.txt").read_text() == "novel-v2"
            files = (await session.execute(select(CurrentFile).where(CurrentFile.work_id == str(work_id)))).scalars().all()
            assert len(files) == 1 and files[0].local_path.endswith("/versions/2/novel.txt")
            versions = (await session.execute(select(func.count(PixivVersion.id)).where(PixivVersion.work_id == str(work_id)))).scalar_one()
            assert versions == 2
    finally:
        settings.storage_root, settings.remote_check_ttl_seconds = old_root, old_ttl
        await close_redis()


@pytest.mark.asyncio(loop_scope="module")
async def test_series_and_tag_relationships_follow_updates(tmp_path: Path):
    """A real MySQL FK check: series must exist before a new work references it."""
    settings = get_settings()
    old_root, old_ttl = settings.storage_root, settings.remote_check_ttl_seconds
    settings.storage_root, settings.remote_check_ttl_seconds = tmp_path, 0
    pixiv_id = 987651235

    class SeriesPixiv(FakePixiv):
        async def get_novel_snapshot(self, pixiv_id):
            self.calls += 1
            tag = "初音ミク" if self.version == 1 else "原神"
            return RemoteSnapshot(
                pixiv_id=pixiv_id, work_type=WorkType.NOVEL,
                title="series novel", author_id=88, author_name="author",
                series_id="series-test-135", series_order=1,
                tags=[{"name": tag}, {"name": tag}],
                text_content=f"chapter-{self.version}",
                version_token=f"{self.version:064x}",
                metadata={"series": {"id": "series-test-135", "title": "My series"}},
            )

    client = SeriesPixiv()
    try:
        async with SessionLocal() as session:
            await session.execute(delete(PixivWork).where(PixivWork.id == str(pixiv_id)))
            await session.execute(delete(Series).where(Series.id == "series-test-135", Series.type == "novel"))
            await session.commit()
            service = CacheService(session, client, redis_client=get_redis())
            await service.get_novel(pixiv_id)
            assert await session.get(Series, {"type": "novel", "id": "series-test-135"}) is not None
            assert (await session.execute(
                select(func.count()).select_from(WorkTagRelation)
                .where(WorkTagRelation.work_id == str(pixiv_id))
            )).scalar_one() == 1

            client.version = 2
            await service.get_novel(pixiv_id)
            names = (await session.execute(
                select(Tag.name).join(WorkTagRelation, WorkTagRelation.tag_id == Tag.id)
                .where(WorkTagRelation.work_id == str(pixiv_id))
            )).scalars().all()
            assert names == ["原神"]
            history = await service.get_history(pixiv_id, WorkType.NOVEL)
            assert [v.version for v in history.versions] == [2, 1]
    finally:
        settings.storage_root, settings.remote_check_ttl_seconds = old_root, old_ttl
        await close_redis()


@pytest.mark.asyncio(loop_scope="module")
async def test_series_namespaces_and_composite_foreign_keys():
    """小说和漫画合集可以同号，且作品外键必须指向正确类型。"""
    from sqlalchemy.exc import IntegrityError, OperationalError
    shared = "series-overlap-30001"
    async with SessionLocal() as session:
        await session.execute(delete(Series).where(Series.id == shared))
        await session.commit()
        session.add_all([
            Series(id=shared, type="novel", title="小说合集", author_id="1", author_name="A"),
            Series(id=shared, type="manga", title="漫画合集", author_id="2", author_name="B"),
        ])
        await session.commit()
        assert await session.get(Series, {"type": "novel", "id": shared}) is not None
        assert await session.get(Series, {"type": "manga", "id": shared}) is not None
        from app.models.work import SeriesMember
        session.add_all([
            SeriesMember(series_type="novel", series_id=shared, work_id="101", status="discovered"),
            SeriesMember(series_type="manga", series_id=shared, work_id="101", status="discovered"),
        ])
        await session.commit()
        items = (await session.execute(
            select(SeriesMember).where(SeriesMember.series_id == shared)
        )).scalars().all()
        assert len(items) == 2
        # 外键允许相同 remote_id，但 CHECK 不允许把小说挂在漫画系列类型上。
        from sqlalchemy import text
        # asyncmy maps MySQL 3819 (CHECK violation) to OperationalError,
        # whereas other MySQL drivers may surface IntegrityError.
        with pytest.raises((IntegrityError, OperationalError)):
            await session.execute(text(
                "INSERT INTO works (work_kind,id,type,status,series_type,series_id,title,author_id,"
                "author_name,page_count,version_token) VALUES "
                "('novel','9876500001','novel','active','manga',:sid,'bad','1','A',1,:token)"
            ), {"sid": shared, "token": "a" * 64})
            await session.commit()
        await session.rollback()
        await session.execute(delete(Series).where(Series.id == shared))
        await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_mysql_accepts_ugoira_archive_file_types():
    """The checked-in manual DDL must accept every Ugoira file type used by code."""
    from app.models.work import PixivAsset
    from app.services.cache_service import now_utc

    work_id = "987651236"
    async with SessionLocal() as session:
        await session.execute(delete(PixivWork).where(PixivWork.id == work_id))
        await session.commit()

        work = PixivWork(
            id=work_id,
            work_type=WorkType.UGOIRA,
            status="active",
            title="ugoira",
            author_id="1",
            author_name="artist",
            page_count=2,
            metadata_json={},
            version_token="f" * 64,
            current_version_no=1,
            last_checked_at=now_utc(),
            cached_at=now_utc(),
        )
        session.add(work)
        await session.flush()

        version = PixivVersion(
            work_kind="illust", work_id=work_id,
            version_no=1,
            version_token="f" * 64,
            title="ugoira",
            tags_snapshot=[],
            metadata_json={},
            storage_path="/tmp/ugoira",
            created_at=now_utc(),
        )
        session.add(version)
        await session.flush()

        for index, file_type in enumerate(("ugoira_zip", "ugoira_meta", "ugoira_mp4")):
            path = f"/tmp/ugoira/{file_type}"
            session.add(PixivAsset(
                version_id=version.id,
                page_index=index,
                file_type=file_type,
                local_path=path,
                sha256="0" * 64,
                size_bytes=1,
            ))
            session.add(CurrentFile(
                work_kind="illust", work_id=work_id,
                page_index=index,
                file_type=file_type,
                local_path=path,
                sha256="0" * 64,
                size_bytes=1,
            ))
        await session.commit()

        history_types = (await session.execute(
            select(PixivAsset.file_type).where(PixivAsset.version_id == version.id)
        )).scalars().all()
        current_types = (await session.execute(
            select(CurrentFile.file_type).where(CurrentFile.work_id == work_id)
        )).scalars().all()
        assert set(history_types) == {"ugoira_zip", "ugoira_meta", "ugoira_mp4"}
        assert set(current_types) == {"ugoira_zip", "ugoira_meta", "ugoira_mp4"}


@pytest.mark.asyncio(loop_scope="module")
async def test_manual_ddl_records_expected_schema_version():
    from app.core.schema_version import EXPECTED_SCHEMA_VERSION
    async with SessionLocal() as session:
        actual = (await session.execute(
            text("SELECT version FROM schema_version WHERE id = 1")
        )).scalar_one()
        assert actual == EXPECTED_SCHEMA_VERSION


@pytest.mark.asyncio(loop_scope="module")
async def test_redis_stream_archive_job_lifecycle():
    from app.services.archive_jobs import ArchiveJobQueue

    settings = get_settings()
    suffix = uuid.uuid4().hex
    old = {
        "archive_job_stream": settings.archive_job_stream,
        "archive_job_group": settings.archive_job_group,
        "archive_job_status_prefix": settings.archive_job_status_prefix,
        "archive_job_dedupe_prefix": settings.archive_job_dedupe_prefix,
        "archive_job_claim_idle_ms": settings.archive_job_claim_idle_ms,
        "archive_job_retry_zset": settings.archive_job_retry_zset,
        "archive_job_index_zset": settings.archive_job_index_zset,
        "archive_job_status_index_prefix": settings.archive_job_status_index_prefix,
        "archive_job_dead_stream": settings.archive_job_dead_stream,
    }
    settings.archive_job_stream = f"test:archive:jobs:{suffix}"
    settings.archive_job_group = f"test-workers-{suffix}"
    settings.archive_job_status_prefix = f"test:archive:job:{suffix}:"
    settings.archive_job_dedupe_prefix = f"test:archive:dedupe:{suffix}:"
    settings.archive_job_retry_zset = f"test:archive:retry:{suffix}"
    settings.archive_job_index_zset = f"test:archive:index:{suffix}"
    settings.archive_job_status_index_prefix = f"test:archive:status:{suffix}:"
    settings.archive_job_dead_stream = f"test:archive:dead:{suffix}"
    settings.archive_job_claim_idle_ms = 1000

    redis_client = get_redis()
    queue = ArchiveJobQueue(redis_client)
    try:
        first = await queue.enqueue(
            WorkType.UGOIRA,
            778899,
            force_refresh=True,
            source_id=11,
        )
        assert first["status"] == "queued"
        assert first["kind"] == "illust"
        assert first["source_ids"] == [11]

        duplicate = await queue.enqueue(
            WorkType.ILLUST,
            778899,
            force_refresh=True,
            source_id=12,
        )
        assert duplicate["job_id"] == first["job_id"]
        assert duplicate["deduplicated"] is True
        assert duplicate["source_ids"] == [11, 12]

        item = await queue.read_one("test-consumer", block_ms=100)
        assert item is not None
        stream_id, job_id = item
        assert job_id == first["job_id"]

        running = await queue.mark_running(job_id, "test-consumer")
        assert running["status"] == "running"
        assert running["attempts"] == 1
        assert running["source_ids"] == [11, 12]

        await queue.touch(stream_id, "test-consumer")
        await queue.mark_succeeded(job_id, {"version": 1})
        await queue.ack(stream_id)

        final = await queue.get(job_id)
        assert final["status"] == "succeeded"
        assert final["result"] == {"version": 1}
        assert final["source_ids"] == [11, 12]

        retried = await queue.retry(job_id)
        assert retried["job_id"] != job_id
        assert retried["status"] == "queued"
        assert retried["source_ids"] == [11, 12]

        retry_item = await queue.read_one("test-consumer", block_ms=100)
        assert retry_item is not None
        await queue.mark_failed(retry_item[1], RuntimeError("test failure"))
        await queue.ack(retry_item[0])
        retry_final = await queue.get(retry_item[1])
        assert retry_final["status"] == "failed"
        assert retry_final["error_type"] == "RuntimeError"
    finally:
        await redis_client.delete(settings.archive_job_stream)
        for key in await redis_client.keys(f"test:archive:*:{suffix}*"):
            await redis_client.delete(key)
        for key, value in old.items():
            setattr(settings, key, value)


@pytest.mark.asyncio(loop_scope="module")
async def test_backup_restore_roundtrip_against_mysql8(tmp_path: Path):
    from app.maintenance.backup import ArchiveBackupManager

    settings = get_settings()
    old = {
        "storage_root": settings.storage_root,
        "backup_root": settings.backup_root,
        "storage_min_free_bytes": settings.storage_min_free_bytes,
        "maintenance_database_url": settings.maintenance_database_url,
    }
    settings.storage_root = tmp_path / "storage"
    settings.backup_root = tmp_path / "backups"
    settings.storage_min_free_bytes = 0
    settings.maintenance_database_url = ""
    settings.storage_root.mkdir(parents=True)
    settings.backup_root.mkdir(parents=True)

    probe_name = f"restore-probe-{uuid.uuid4().hex}"
    file_path = settings.storage_root / "novel/backup-probe/versions/1/novel.txt"
    file_path.parent.mkdir(parents=True)
    file_path.write_text("before-backup", encoding="utf-8")

    manager = ArchiveBackupManager()
    try:
        created = await manager.create("ci-roundtrip")
        backup_path = Path(created["backup_path"])
        assert manager.verify(backup_path)["ok"] is True

        file_path.write_text("mutated-after-backup", encoding="utf-8")
        async with SessionLocal() as session:
            session.add(Tag(name=probe_name))
            await session.commit()

        restored = await manager.restore(
            backup_path,
            confirm_destructive_restore=True,
        )
        assert restored["restored"] is True
        assert file_path.read_text(encoding="utf-8") == "before-backup"

        async with SessionLocal() as session:
            probe = (await session.execute(
                select(Tag.id).where(Tag.name == probe_name)
            )).scalar_one_or_none()
            assert probe is None
    finally:
        for key, value in old.items():
            setattr(settings, key, value)



@pytest.mark.asyncio(loop_scope="module")
async def test_mysql_sync_source_schema_and_persistence():
    remote_user_id = "9988776655"
    async with SessionLocal() as session:
        await session.execute(
            delete(SyncSource).where(
                SyncSource.source_type == SyncSourceType.AUTHOR,
                SyncSource.remote_user_id == remote_user_id,
            )
        )
        await session.commit()

        source = SyncSource(
            source_type=SyncSourceType.AUTHOR,
            remote_user_id=remote_user_id,
            restrict_mode=SyncRestrict.PUBLIC,
            include_illust=True,
            include_novel=True,
            enabled=True,
            interval_seconds=3600,
            frontier_json={"illust": ["100"], "novel": ["200"]},
        )
        session.add(source)
        await session.commit()
        await session.refresh(source)

        loaded = await session.get(SyncSource, source.id)
        assert loaded is not None
        assert loaded.source_type == SyncSourceType.AUTHOR
        assert loaded.frontier_json == {
            "illust": ["100"],
            "novel": ["200"],
        }

        await session.delete(loaded)
        await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_redis_stream_sync_job_lifecycle():
    from app.services.sync_jobs import SyncJobQueue

    settings = get_settings()
    suffix = uuid.uuid4().hex
    old = {
        "sync_job_stream": settings.sync_job_stream,
        "sync_job_group": settings.sync_job_group,
        "sync_job_status_prefix": settings.sync_job_status_prefix,
        "sync_job_dedupe_prefix": settings.sync_job_dedupe_prefix,
        "sync_job_claim_idle_ms": settings.sync_job_claim_idle_ms,
    }
    settings.sync_job_stream = f"test:sync:jobs:{suffix}"
    settings.sync_job_group = f"test-sync-workers-{suffix}"
    settings.sync_job_status_prefix = f"test:sync:job:{suffix}:"
    settings.sync_job_dedupe_prefix = f"test:sync:dedupe:{suffix}:"
    settings.sync_job_claim_idle_ms = 1000

    redis_client = get_redis()
    queue = SyncJobQueue(redis_client)
    try:
        first = await queue.enqueue(12345, full=False)
        assert first["status"] == "queued"
        assert first["source_id"] == 12345

        duplicate = await queue.enqueue(12345, full=True)
        assert duplicate["job_id"] == first["job_id"]
        assert duplicate["deduplicated"] is True
        assert duplicate["full"] is True

        item = await queue.read_one("sync-test-consumer", block_ms=100)
        assert item is not None
        stream_id, job_id = item

        running = await queue.mark_running(job_id, "sync-test-consumer")
        assert running["status"] == "running"
        assert running["attempts"] == 1
        assert running["full"] is True

        await queue.touch(stream_id, "sync-test-consumer")
        await queue.mark_succeeded(job_id, {"discovered": 4})
        await queue.ack(stream_id)

        final = await queue.get(job_id)
        assert final["status"] == "succeeded"
        assert final["result"] == {"discovered": 4}

        retried = await queue.retry(job_id)
        assert retried["job_id"] != job_id
        assert retried["full"] is True

        retry_item = await queue.read_one("sync-test-consumer", block_ms=100)
        assert retry_item is not None
        await queue.mark_failed(retry_item[1], RuntimeError("sync failed"))
        await queue.ack(retry_item[0])
        failed = await queue.get(retry_item[1])
        assert failed["status"] == "failed"
        assert failed["error_type"] == "RuntimeError"
    finally:
        await redis_client.delete(settings.sync_job_stream)
        for key in await redis_client.keys(f"test:sync:*:{suffix}*"):
            await redis_client.delete(key)
        for key, value in old.items():
            setattr(settings, key, value)



@pytest.mark.asyncio(loop_scope="module")
async def test_archive_job_finalizing_creates_followup_for_late_source():
    from app.services.archive_jobs import ArchiveJobQueue

    settings = get_settings()
    suffix = uuid.uuid4().hex
    old = {
        "archive_job_stream": settings.archive_job_stream,
        "archive_job_group": settings.archive_job_group,
        "archive_job_status_prefix": settings.archive_job_status_prefix,
        "archive_job_dedupe_prefix": settings.archive_job_dedupe_prefix,
        "archive_job_claim_idle_ms": settings.archive_job_claim_idle_ms,
        "archive_job_retry_zset": settings.archive_job_retry_zset,
        "archive_job_index_zset": settings.archive_job_index_zset,
        "archive_job_status_index_prefix": settings.archive_job_status_index_prefix,
        "archive_job_dead_stream": settings.archive_job_dead_stream,
    }
    settings.archive_job_stream = f"test:archive:finalize:{suffix}"
    settings.archive_job_group = f"test-finalize-workers-{suffix}"
    settings.archive_job_status_prefix = f"test:archive:finalize:job:{suffix}:"
    settings.archive_job_dedupe_prefix = f"test:archive:finalize:dedupe:{suffix}:"
    settings.archive_job_retry_zset = f"test:archive:finalize:retry:{suffix}"
    settings.archive_job_index_zset = f"test:archive:finalize:index:{suffix}"
    settings.archive_job_status_index_prefix = f"test:archive:finalize:status:{suffix}:"
    settings.archive_job_dead_stream = f"test:archive:finalize:dead:{suffix}"
    settings.archive_job_claim_idle_ms = 1000

    redis_client = get_redis()
    queue = ArchiveJobQueue(redis_client)
    try:
        first = await queue.enqueue(
            WorkType.ILLUST, 445566, source_id=101
        )
        item = await queue.read_one("finalize-consumer", block_ms=100)
        assert item is not None
        stream_id, job_id = item
        await queue.mark_running(job_id, "finalize-consumer")
        finalizing = await queue.mark_finalizing(job_id)
        assert finalizing["status"] == "finalizing"

        late = await queue.enqueue(
            WorkType.ILLUST, 445566, source_id=202
        )
        assert late["job_id"] != first["job_id"]
        assert late["source_ids"] == [202]

        await queue.mark_succeeded(job_id, {"version": 1})
        await queue.ack(stream_id)

        late_item = await queue.read_one("finalize-consumer", block_ms=100)
        assert late_item is not None
        assert late_item[1] == late["job_id"]
        await queue.mark_failed(late_item[1], RuntimeError("intentional"))
        await queue.ack(late_item[0])
    finally:
        await redis_client.delete(settings.archive_job_stream)
        for key in await redis_client.keys(f"test:archive:finalize:*{suffix}*"):
            await redis_client.delete(key)
        for key, value in old.items():
            setattr(settings, key, value)


@pytest.mark.asyncio(loop_scope="module")
async def test_library_api_service_filters_sources_history_and_stats(tmp_path: Path):
    from datetime import datetime

    from app.services.library_service import LibraryService
    from app.services.work_sources import record_work_sources

    settings = get_settings()
    old_root = settings.storage_root
    old_ttl = settings.remote_check_ttl_seconds
    settings.storage_root = tmp_path
    settings.remote_check_ttl_seconds = 0

    work_id = 987651299
    remote_user_id = f"lib-{uuid.uuid4().hex[:12]}"
    tag_name = f"library-tag-{uuid.uuid4().hex[:10]}"

    class LibraryPixiv(FakePixiv):
        async def get_novel_snapshot(self, pixiv_id):
            self.calls += 1
            return RemoteSnapshot(
                pixiv_id=pixiv_id,
                work_type=WorkType.NOVEL,
                title="library-query-title",
                caption="library query caption",
                author_id=424242,
                author_name="Library Author",
                tags=[{"name": tag_name, "translated_name": "library translated"}],
                created_at=datetime(2026, 1, 2, 3, 4, 5),
                updated_at=datetime(2026, 1, 3, 3, 4, 5),
                text_content="library novel body searchable",
                version_token="9" * 64,
                metadata={"probe": "library"},
            )

    try:
        async with SessionLocal() as session:
            await session.execute(
                delete(PixivWork).where(PixivWork.id == str(work_id))
            )
            await session.execute(
                delete(SyncSource).where(
                    SyncSource.remote_user_id == remote_user_id
                )
            )
            await session.commit()

            source = SyncSource(
                source_type=SyncSourceType.BOOKMARKS,
                remote_user_id=remote_user_id,
                restrict_mode=SyncRestrict.PUBLIC,
                include_illust=True,
                include_novel=True,
                enabled=True,
                interval_seconds=3600,
            )
            session.add(source)
            await session.commit()
            await session.refresh(source)
            source_id = source.id  # CacheService rolls back an optimistic read, expiring ORM objects.

            cached = await CacheService(
                session,
                LibraryPixiv(),
                redis_client=get_redis(),
            ).get_novel(work_id)
            assert cached.version == 1

            await record_work_sources(
                session,
                str(work_id),
                [source_id], work_kind="novel",
            )
            relation = await session.get(
                WorkSource,
                {"work_kind": "novel", "work_id": str(work_id), "source_id": source_id},
            )
            assert relation is not None

            library = LibraryService(session)
            listing = await library.list_works(
                page=1,
                page_size=10,
                q="library-query",
                work_types=[WorkType.NOVEL],
                statuses=[WorkStatus.ACTIVE],
                author_id="424242",
                tags=[tag_name],
                tag_mode="all",
                source_id=source_id,
                is_ai=False,
                x_restrict=0,
                search_novel_text=False,
                sort="cached_at",
                order="desc",
            )
            assert listing.pagination.total == 1
            item = listing.items[0]
            assert item.pixiv_id == work_id
            assert item.tags[0].name == tag_name
            assert item.source_ids == [source_id]
            assert item.current_file_count == 1
            assert item.current_size_bytes > 0

            detail = await library.get_work(
                work_id,
                include_content=True,
                include_raw_meta=True,
                include_paths=False,
            )
            assert detail is not None
            assert detail.novel_content == "library novel body searchable"
            assert detail.raw_meta["probe"] == "library"
            assert detail.sources[0].source_id == source_id
            assert detail.current_files[0].download_url.endswith("/novel.txt")
            assert detail.current_files[0].local_path is None

            history = await library.get_history(
                work_id,
                include_content=True,
            )
            assert history is not None
            assert history.current_version == 1
            assert history.versions[0].novel_content == "library novel body searchable"

            integrity = await library.verify_work(work_id, verify_hash=True)
            assert integrity is not None
            assert integrity["ok"] is True
            assert integrity["files"][0]["hash_ok"] is True

            author = await library.get_author("424242")
            assert author is not None
            assert author.works >= 1
            authors = await library.list_authors(
                page=1,
                page_size=10,
                q="Library Author",
            )
            assert any(row.author_id == 424242 for row in authors.items)

            tags = await library.list_tags(
                page=1,
                page_size=10,
                q=tag_name,
            )
            assert tags.pagination.total == 1
            assert tags.items[0].name == tag_name

            stats = await library.stats()
            assert stats.works_total >= 1
            assert stats.works_by_type["novel"] >= 1
            assert stats.works_by_type["ugoira"] >= 0
            assert stats.current_storage_bytes >= item.current_size_bytes
            assert stats.archive_storage_bytes >= stats.current_storage_bytes
            assert stats.source_links >= 1

            await session.execute(
                delete(PixivWork).where(PixivWork.id == str(work_id))
            )
            await session.execute(
                delete(SyncSource).where(SyncSource.id == source_id)
            )
            await session.execute(delete(Tag).where(Tag.name == tag_name))
            await session.commit()
    finally:
        settings.storage_root = old_root
        settings.remote_check_ttl_seconds = old_ttl



@pytest.mark.asyncio(loop_scope="module")
async def test_archive_retry_dead_letter_and_replay_lifecycle():
    """真实 Redis 验证 retry_wait、到期重投、dead 和 replay 全链路。"""
    import time

    from app.core.errors import PixivUnavailableError
    from app.services.archive_jobs import ArchiveJobQueue

    settings = get_settings()
    suffix = uuid.uuid4().hex
    old = {
        "archive_job_stream": settings.archive_job_stream,
        "archive_job_group": settings.archive_job_group,
        "archive_job_status_prefix": settings.archive_job_status_prefix,
        "archive_job_dedupe_prefix": settings.archive_job_dedupe_prefix,
        "archive_job_retry_zset": settings.archive_job_retry_zset,
        "archive_job_index_zset": settings.archive_job_index_zset,
        "archive_job_status_index_prefix": settings.archive_job_status_index_prefix,
        "archive_job_dead_stream": settings.archive_job_dead_stream,
        "archive_job_claim_idle_ms": settings.archive_job_claim_idle_ms,
        "archive_job_retry_base_seconds": settings.archive_job_retry_base_seconds,
        "archive_job_retry_max_seconds": settings.archive_job_retry_max_seconds,
    }
    settings.archive_job_stream = f"test:retry:stream:{suffix}"
    settings.archive_job_group = f"test-retry-group-{suffix}"
    settings.archive_job_status_prefix = f"test:retry:job:{suffix}:"
    settings.archive_job_dedupe_prefix = f"test:retry:dedupe:{suffix}:"
    settings.archive_job_retry_zset = f"test:retry:zset:{suffix}"
    settings.archive_job_index_zset = f"test:retry:index:{suffix}"
    settings.archive_job_status_index_prefix = f"test:retry:status:{suffix}:"
    settings.archive_job_dead_stream = f"test:retry:dead:{suffix}"
    settings.archive_job_claim_idle_ms = 1000
    settings.archive_job_retry_base_seconds = 1
    settings.archive_job_retry_max_seconds = 4

    redis_client = get_redis()
    queue = ArchiveJobQueue(redis_client)
    try:
        created = await queue.enqueue(
            WorkType.ILLUST,
            55667788,
            source_ids=[7, 9],
        )
        assert created["status"] == "queued"
        assert created["source_ids"] == [7, 9]

        first_item = await queue.read_one("retry-consumer", block_ms=100)
        assert first_item is not None
        first_stream_id, job_id = first_item
        running = await queue.mark_running(job_id, "retry-consumer")
        assert running["attempts"] == 1

        exc = PixivUnavailableError("temporary upstream timeout")
        delay = queue.retry_delay_seconds(running["attempts"])
        assert delay == 1
        await queue.schedule_retry(
            first_stream_id,
            job_id,
            exc,
            delay_seconds=delay,
        )

        waiting = await queue.get(job_id)
        assert waiting["status"] == "retry_wait"
        assert waiting["error_type"] == "PixivUnavailableError"
        assert waiting["source_ids"] == [7, 9]

        # 将 retry score 调整到过去，避免测试真的等待退避时间。
        await redis_client.zadd(queue.retry_zset, {job_id: time.time() - 1})
        assert await queue.promote_due_retries() == 1

        queued_again = await queue.get(job_id)
        assert queued_again["status"] == "queued"

        second_item = await queue.read_one("retry-consumer", block_ms=100)
        assert second_item is not None
        second_stream_id, second_job_id = second_item
        assert second_job_id == job_id
        running_again = await queue.mark_running(job_id, "retry-consumer")
        assert running_again["attempts"] == 2
        assert queue.retry_delay_seconds(2) == 2

        await queue.mark_dead(
            job_id,
            exc,
            reason="retry_exhausted",
        )
        await queue.ack(second_stream_id)

        dead = await queue.get(job_id)
        assert dead["status"] == "dead"
        assert dead["dead_reason"] == "retry_exhausted"

        dead_page = await queue.list_jobs(status="dead", page=1, page_size=20)
        assert dead_page["pagination"]["total"] == 1
        assert dead_page["items"][0]["job_id"] == job_id

        stats = await queue.queue_stats()
        assert stats["retry_wait"] == 0
        assert stats["dead_letter_events"] == 1
        assert stats["status_counts"]["dead"] == 1

        replayed = await queue.replay(job_id)
        assert replayed["job_id"] != job_id
        assert replayed["status"] == "queued"
        assert replayed["source_ids"] == [7, 9]
    finally:
        for key in await redis_client.keys(f"*{suffix}*"):
            await redis_client.delete(key)
        for key, value in old.items():
            setattr(settings, key, value)


@pytest.mark.asyncio(loop_scope="module")
async def test_mysql_watchlist_source_enum_preserves_other_source_types():
    """CI 以 v7 DDL 初始化 MySQL，验证新增的追更同步来源可持久化。"""
    source_id = None
    async with SessionLocal() as session:
        row = SyncSource(
            source_type=SyncSourceType.WATCHLIST,
            remote_user_id="novel",
            restrict_mode=SyncRestrict.PUBLIC,
            include_illust=False,
            include_novel=True,
            interval_seconds=21600,
            enabled=False,
        )
        session.add(row)
        await session.commit()
        source_id = row.id
        try:
            loaded = await session.get(SyncSource, source_id)
            assert loaded.source_type == SyncSourceType.WATCHLIST
            assert loaded.remote_user_id == "novel"
            assert loaded.include_novel is True
        finally:
            await session.execute(delete(SyncSource).where(SyncSource.id == source_id))
            await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_tag_relation_deduplicates_mysql_collation_equivalent_names():
    """复现：MySQL utf8mb4_unicode_ci 把 Python 不同大小写标签解析成同一个 tag_id。

    旧实现仅按 Python 标签名去重，会在后续 autoflush 插入重复 (work_id, tag_id)。
    本测试用真实 MySQL 验证重复候选关系不会产生 1062。
    """
    work_id = "987651260"
    label = "CaseFoldTag987651260"
    async with SessionLocal() as session:
        await session.execute(delete(PixivWork).where(
            PixivWork.work_kind == "novel", PixivWork.id == work_id,
        ))
        await session.execute(delete(Tag).where(Tag.name == label))
        await session.commit()
        try:
            session.add(PixivWork(
                work_kind="novel",
                id=work_id,
                work_type=WorkType.NOVEL,
                status=WorkStatus.ACTIVE,
                title="MySQL collation regression",
                author_id="1",
                author_name="test",
                metadata_json={},
                version_token="1" * 64,
            ))
            await session.flush()
            service = CacheService(session, FakePixiv(), redis_client=get_redis())
            tags = [{"name": label}, {"name": label.lower()}, {"name": label}]
            await service._sync_tags(work_id, tags, work_kind="novel")
            await session.commit()

            query = select(WorkTagRelation.tag_id).where(
                WorkTagRelation.work_kind == "novel", WorkTagRelation.work_id == work_id,
            )
            first = (await session.execute(query)).scalars().all()
            assert len(first) == 1

            # 重复运行也不能插入第二条 (work_id, tag_id)。
            await service._sync_tags(work_id, tags, work_kind="novel")
            await session.commit()
            second = (await session.execute(query)).scalars().all()
            assert second == first
        finally:
            await session.rollback()
            await session.execute(delete(PixivWork).where(
                PixivWork.work_kind == "novel", PixivWork.id == work_id,
            ))
            await session.execute(delete(Tag).where(Tag.name == label))
            await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_parallel_archives_share_new_tag_and_series_without_duplicate_rows(tmp_path: Path):
    """Two independent MySQL sessions start with snapshots that cannot see the shared tag/series."""
    import asyncio
    settings = get_settings()
    old_root, old_ttl = settings.storage_root, settings.remote_check_ttl_seconds
    settings.storage_root, settings.remote_check_ttl_seconds = tmp_path, 0
    ids = [987651271, 987651272, 987651273]
    label = "ConcurrentTag_" + uuid.uuid4().hex
    sid = "race-" + uuid.uuid4().hex[:24]
    class SharedPixiv(FakePixiv):
        async def get_novel_snapshot(self, pixiv_id):
            return RemoteSnapshot(
                pixiv_id=pixiv_id, work_type=WorkType.NOVEL, title="concurrent",
                series_id=sid, series_order=1, author_id=1, author_name="test",
                tags=[{"name": label}, {"name": label.lower()}], text_content="test",
                version_token="c" * 64, metadata={"series": {"title": "shared"}},
            )
    async def archive(pixiv_id):
        async with SessionLocal() as session:
            return await CacheService(session, SharedPixiv(), redis_client=get_redis()).get_novel(pixiv_id)
    try:
        # Real concurrent full archives check the shared series and relations.
        results = await asyncio.gather(*(archive(i) for i in ids))
        assert all(r.source == "remote-created" for r in results)
        async with SessionLocal() as session:
            assert (await session.execute(select(func.count()).select_from(Tag).where(
                Tag.name == label))).scalar_one() == 1
            assert (await session.execute(select(func.count()).select_from(Series).where(
                Series.type == "novel", Series.id == sid))).scalar_one() == 1
            assert (await session.execute(select(func.count()).select_from(WorkTagRelation).where(
                WorkTagRelation.work_kind == "novel", WorkTagRelation.work_id.in_([str(i) for i in ids])
            ))).scalar_one() == len(ids)
        # Deterministically establish two stale read snapshots before either
        # inserts a second shared tag. The second current read must see the ID.
        fresh = label + "_stale"
        entered = asyncio.Event()
        lock = asyncio.Lock()
        count = 0
        async def add_with_snapshot(wid):
            nonlocal count
            async with SessionLocal() as session:
                assert (await session.execute(select(Tag.id).where(Tag.name == fresh))).scalar_one_or_none() is None
                async with lock:
                    count += 1
                    if count == 2:
                        entered.set()
                await asyncio.wait_for(entered.wait(), timeout=10)
                await CacheService(session, SharedPixiv(), redis_client=get_redis())._sync_tags(
                    str(wid), [{"name": fresh}], work_kind="novel")
                await session.commit()
        await asyncio.gather(*(add_with_snapshot(i) for i in ids[:2]))
        async with SessionLocal() as session:
            assert (await session.execute(select(func.count()).select_from(Tag).where(
                Tag.name == fresh))).scalar_one() == 1
            assert (await session.execute(select(func.count()).select_from(WorkTagRelation)
                .join(Tag, Tag.id == WorkTagRelation.tag_id).where(Tag.name == fresh))).scalar_one() == 2
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(PixivWork).where(PixivWork.work_kind == "novel",
                PixivWork.id.in_([str(i) for i in ids])))
            await session.execute(delete(Series).where(Series.type == "novel", Series.id == sid))
            await session.execute(delete(Tag).where(Tag.name.in_([label, label + "_stale"])))
            await session.commit()
        settings.storage_root, settings.remote_check_ttl_seconds = old_root, old_ttl
        await close_redis()


@pytest.mark.asyncio(loop_scope="module")
async def test_browse_mixed_namespace_mysql():
    """MySQL ENUM result processor must accept standalone illustrations."""
    from app.api.browse import browse, group_query
    aid = "987652901"
    wid = "987652902"
    sid = "987652903"
    async with SessionLocal() as session:
        try:
            session.add(Series(type="manga", id=sid, title="manga", author_id=aid, author_name="regression"))
            await session.flush()
            for kind, typ, series_id in (("illust", WorkType.ILLUST, None),
                                        ("novel", WorkType.NOVEL, None)):
                session.add(PixivWork(work_kind=kind, id=wid, work_type=typ,
                    title="standalone", author_id=aid, author_name="regression",
                    status=WorkStatus.ACTIVE, version_token="a"*64))
            session.add(PixivWork(work_kind="illust", id="987652904", work_type=WorkType.MANGA,
                series_type="manga", series_id=sid, title="manga chapter", series_order=2,
                author_id=aid, author_name="regression", status=WorkStatus.ACTIVE, version_token="b"*64))
            first_id = "987652905"
            session.add(PixivWork(work_kind="illust", id=first_id, work_type=WorkType.MANGA,
                series_type="manga", series_id=sid, title="first chapter", series_order=1,
                author_id=aid, author_name="regression", status=WorkStatus.ACTIVE, version_token="c"*64))
            await session.flush()
            for work_id in ("987652904", first_id):
                for i in range(2):
                    session.add(CurrentFile(work_kind="illust", work_id=work_id, page_index=i,
                        file_type="image", local_path=str(get_settings().storage_root.resolve() /
                            "manga" / work_id / "versions" / "1" / f"{i}.jpg"), size_bytes=1))
            await session.commit()
            result = await browse(page=1, page_size=20, kind=None, q=None,
                author_id=aid, tag=None, grouping="all", search_text=False, session=session)
            assert {(item["entity"], item["namespace"]) for item in result["items"]} == {
                ("work", "illust"), ("work", "novel"), ("series", "manga")}
            assert result["pagination"]["total"] == 3
            manga = next(item for item in result["items"] if item["entity"] == "series")
            assert manga["archived_works"] == 2
            assert manga["cover"]["page_index"] == 0
            assert f"/{first_id}/" in manga["cover"]["download_url"]
            # Compare the unfiltered fast path with a full merge on the same
            # snapshot; other integration tests may have left additional cards.
            groups = group_query().subquery()
            expected = (await session.execute(select(groups).order_by(
                groups.c.recent.desc(), groups.c.entity, groups.c.namespace, groups.c.identifier
            ))).all()
            for page in (1, 2):
                result = await browse(page=page, page_size=2, kind=None, q=None,
                    author_id=None, tag=None, grouping="all", search_text=False, session=session)
                assert result["pagination"]["total"] == len(expected)
                assert [(x["entity"], x["namespace"], x["id"], x["recent"]) for x in result["items"]] == (
                    expected[(page - 1) * 2:page * 2])
            from app.services.library_service import LibraryService
            authors = await LibraryService(session).list_authors(
                page=1, page_size=1, q=aid, compact=True)
            assert authors.pagination.total == 1
            assert authors.items[0].works == 4
        finally:
            await session.rollback()
            await session.execute(delete(PixivWork).where(PixivWork.author_id == aid))
            await session.execute(delete(Series).where(Series.type == "manga", Series.id == sid))
            await session.commit()


@pytest.mark.asyncio(loop_scope="module")
async def test_resource_ledger_concurrent_observations_mysql():
    import asyncio
    from app.models.work import ResourceStatus
    from app.core.errors import PixivNotFoundError
    from app.services.resource_status import ResourceLedger
    rid = "987652990"
    async def record(source_id):
        async with SessionLocal() as session:
            row = await ResourceLedger(session).failure("novel", rid, "primary:42",
                PixivNotFoundError("missing"), metadata={"source_ids": [source_id]})
            await session.commit()
            return row.failure_count
    try:
        assert await asyncio.gather(record(1), record(2)) == [1, 1]
        async with SessionLocal() as session:
            row = await session.get(ResourceStatus, ("novel", rid, "primary:42"))
            assert row.source_ids == [1, 2] and row.missing_count == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(ResourceStatus).where(ResourceStatus.resource_id == rid))
            await session.commit()
        await close_redis()
