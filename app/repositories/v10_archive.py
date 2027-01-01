"""V10 archive data access. No HTTP, queue or filesystem mutation.

The archive service owns the work lease, filesystem publication and transaction
commit. Expected version is checked again under a DB row lock before publishing.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re

from sqlalchemy import delete, select, text, update, case, func
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.v10 import Author, Work, WorkVersion, WorkVersionFile, Tag, WorkTagRelation, Series, SeriesMember
from app.schemas.pixiv import RemoteSnapshot


class V10Conflict(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt and dt.tzinfo else dt


def namespace(kind):
    value = getattr(kind, 'value', kind)
    if value not in ('novel', 'illust', 'manga', 'ugoira'):
        raise ValueError('Invalid work type')
    return 'novel' if value == 'novel' else 'illust'


def upsert(session, model, values, keys, updates):
    dialect = session.get_bind().dialect.name
    if dialect == 'mysql':
        stmt = mysql_insert(model).values(**values)
        return stmt.on_duplicate_key_update(**(updates or {keys[0]: getattr(model, keys[0])}))
    if dialect == 'sqlite':
        stmt = sqlite_insert(model).values(**values)
        return (stmt.on_conflict_do_update(index_elements=keys, set_=updates) if updates else
                stmt.on_conflict_do_nothing(index_elements=keys))
    raise RuntimeError(f'Unsupported DB dialect: {dialect}')


DISCOVERY_RANK = {k: i for i, k in enumerate(('legacy_unknown','related_bookmark','related_follow','direct_bookmark','direct_follow'))}


@dataclass(frozen=True)
class RegisteredFile:
    page_index: int
    file_type: str
    file_path: str
    file_size: int
    file_hash: str

    @classmethod
    def from_materialized(cls, folder: Path, item: dict):
        path = Path(item['local_path'])
        rel = path.relative_to(folder)
        if not rel.parts or '..' in rel.parts or path.resolve() != path or not path.is_file():
            raise ValueError('Unsafe or missing materialized file')
        return cls(item['page_index'], item['file_type'], rel.as_posix(), item['size_bytes'], item['sha256'])

    def validate(self):
        p = Path(self.file_path)
        if (p.is_absolute() or not p.parts or '..' in p.parts or any(x.startswith('.') for x in p.parts)
                or '\\' in self.file_path or self.page_index < 0 or self.file_size < 0 or (self.file_size == 0 and self.file_type != 'novel_txt') or not re.fullmatch('[0-9a-fA-F]{64}', self.file_hash)):
            raise ValueError('Invalid registered file')
        if self.file_type not in ('image','video','ugoira_zip','ugoira_meta','ugoira_mp4','novel_txt','cover'):
            raise ValueError('Invalid file type')


class ArchiveRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def assert_schema(self):
        version = (await self.session.execute(text('SELECT version FROM schema_version WHERE id=1'))).scalar_one_or_none()
        if version != 10:
            raise RuntimeError('V10 repository requires schema_version=10')

    async def author(self, author_id, *, name='', account=None, discovery_type='legacy_unknown'):
        if discovery_type not in DISCOVERY_RANK:
            raise ValueError('Invalid discovery type')
        author_id = str(author_id)
        values = dict(id=author_id, name=(name or '')[:128], account=account[:128] if account else None, discovery_type=discovery_type)
        updates = {}
        if name:
            updates['name'] = values['name']
        if account:
            updates['account'] = values['account']
        # All writes happen atomically; never demote a previously direct author.
        rank = case(DISCOVERY_RANK, value=Author.discovery_type, else_=0)
        updates['discovery_type'] = case((rank < DISCOVERY_RANK[discovery_type], discovery_type), else_=Author.discovery_type)
        await self.session.execute(upsert(self.session, Author, values, ['id'], updates))
        return author_id

    async def get(self, kind, pixiv_id, *, lock=False):
        stmt = select(Work).where(Work.work_kind == namespace(kind), Work.pixiv_id == str(pixiv_id))
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def version(self, work_id, number):
        return (await self.session.execute(select(WorkVersion).where(WorkVersion.work_id == work_id, WorkVersion.version_num == number))).scalar_one_or_none()

    async def current(self, work: Work):
        version = await self.version(work.id, work.current_version_no)
        if version is None or version.version_token != work.version_token:
            raise V10Conflict('Current-version pointer is inconsistent')
        return version

    async def files(self, version_id):
        return list((await self.session.scalars(select(WorkVersionFile).where(WorkVersionFile.version_id == version_id).order_by(WorkVersionFile.page_index, WorkVersionFile.id))).all())

    async def _adjust_count(self, author_id, work_type, delta):
        if work_type not in ('illust','manga','ugoira','novel','novel_series','manga_series'):
            raise ValueError('Unknown count type')
        field = getattr(Author, f'local_{work_type}_count')
        stmt = update(Author).where(Author.id == author_id)
        if delta < 0:
            stmt = stmt.where(field >= -delta)
        res = await self.session.execute(stmt.values({field.key: field + delta}))
        if res.rowcount != 1:
            raise V10Conflict('Author count would become inconsistent')

    async def _tags(self, work_id, tags):
        # Upsert atomically, using database collation to resolve duplicate names.
        wanted = set()
        for item in sorted(tags, key=lambda tag: str(tag.get('name') or '').casefold()):
            name = str(item.get('name') or '')[:128]
            if not name:
                continue
            translation = item.get('translated_name')
            values = dict(name=name, translated_name=str(translation)[:128] if translation else None)
            await self.session.execute(upsert(self.session, Tag, values, ['name'], {'translated_name': values['translated_name']} if translation else {}))
            tid = (await self.session.execute(select(Tag.id).where(Tag.name == name).with_for_update())).scalar_one()
            wanted.add(tid)
        await self.session.execute(delete(WorkTagRelation).where(WorkTagRelation.work_id == work_id))
        self.session.add_all([WorkTagRelation(work_id=work_id, tag_id=tid) for tid in sorted(wanted)])

    async def _series(self, work, snap):
        if not snap.series_id:
            return
        series_type = 'novel' if work.work_kind == 'novel' else 'manga'
        if work.type not in ('novel','manga','illust'):
            raise ValueError('Unexpected series member type')
        s = (await self.session.execute(select(Series).where(Series.type == series_type, Series.pixiv_id == str(snap.series_id)).with_for_update())).scalar_one_or_none()
        if s is None:
            # Author row was locked via upsert, serializing series creation for
            # this author. Unique key handles concurrent inconsistent evidence.
            series_meta = snap.metadata.get('series') or {}
            s = Series(type=series_type, pixiv_id=str(snap.series_id), title=str(series_meta.get('title') or '')[:255], author_id=work.author_id)
            self.session.add(s)
            await self.session.flush()
            await self._adjust_count(work.author_id, series_type + '_series', 1)
        elif s.author_id != work.author_id:
            raise V10Conflict('Series owner conflicts with work owner')
        values = dict(series_id=s.id, pixiv_work_id=work.pixiv_id, work_id=work.id, series_order=snap.series_order, status='archived', last_error=None)
        updates = dict(work_id=work.id,status='archived',last_error=None)
        if snap.series_order is not None:
            updates['series_order'] = func.coalesce(SeriesMember.series_order, snap.series_order)
        await self.session.execute(upsert(self.session, SeriesMember, values, ['series_id','pixiv_work_id'], updates))

    async def _link_discovered_members(self, work):
        """A series listing may know membership when work detail omits it."""
        if work.type not in ('novel','illust','manga'):
            return
        kind = 'novel' if work.work_kind == 'novel' else 'manga'
        series_ids = select(Series.id).where(Series.type==kind,Series.author_id==work.author_id)
        await self.session.execute(update(SeriesMember).where(
            SeriesMember.series_id.in_(series_ids),SeriesMember.pixiv_work_id==work.pixiv_id
        ).values(work_id=work.id,status='archived',last_error=None))

    async def register_version(self, snapshot: RemoteSnapshot, *, expected_version: int | None, storage_path: str, files: list[RegisteredFile]):
        """Register an already-published immutable version; caller commits.

        `expected_version=None` means new work. Preserve legacy version-token
        algorithm in the remote mapper; compression never calls this method.
        """
        if not re.fullmatch('[0-9a-fA-F]{64}', snapshot.version_token) or not Path(storage_path).is_absolute() or not files:
            raise ValueError('Invalid version registration')
        keys = set()
        paths = set()
        for entry in files:
            entry.validate()
            key = (entry.page_index, entry.file_type)
            if key in keys or entry.file_path in paths:
                raise ValueError('Duplicate file identity')
            keys.add(key)
            paths.add(entry.file_path)
        kind = snapshot.work_type.value
        if kind == 'novel' and sum(x.file_type == 'novel_txt' for x in files) != 1:
            raise ValueError('Novel must contain exactly one body file')
        author_data = snapshot.metadata.get('user') or {}
        author_id = await self.author(snapshot.author_id or 0, name=snapshot.author_name, account=author_data.get('account'))
        work = await self.get(kind, snapshot.pixiv_id, lock=True)
        if (work.current_version_no if work else None) != expected_version:
            raise V10Conflict('Work version changed during materialization')
        old = (work.author_id, work.type) if work else None
        number = 1 if work is None else work.current_version_no + 1
        if work is None:
            work = Work(pixiv_id=str(snapshot.pixiv_id), work_kind=namespace(kind))
            self.session.add(work)
        work.type = kind
        work.title = snapshot.title[:255]
        work.caption = snapshot.caption
        work.author_id = author_id
        work.status = 'active'
        work.status_reason = None
        work.x_restrict = snapshot.x_restrict
        work.is_ai = snapshot.is_ai
        work.page_count = len(snapshot.ugoira_frames) if kind == 'ugoira' else (1 if kind == 'novel' else max(1, len(snapshot.assets)))
        work.remote_create_at = utc(snapshot.created_at)
        work.remote_update_at = utc(snapshot.updated_at)
        work.last_checked_at = now()
        work.version_token = snapshot.version_token
        work.current_version_no = number
        await self.session.flush()
        version = WorkVersion(work_id=work.id, version_num=number, version_token=snapshot.version_token, title=work.title, caption=work.caption, tags_snapshot=snapshot.tags, remote_update_at=work.remote_update_at, storage_path=storage_path, archived_at=now())
        self.session.add(version)
        await self.session.flush()
        self.session.add_all([WorkVersionFile(version_id=version.id, page_index=f.page_index, file_type=f.file_type, file_path=f.file_path, file_size=f.file_size, file_hash=f.file_hash.lower()) for f in files])
        if old != (author_id, kind):
            if old:
                await self._adjust_count(*old, -1)
            await self._adjust_count(author_id, kind, 1)
        await self._tags(work.id, snapshot.tags)
        await self._series(work, snapshot)
        await self._link_discovered_members(work)
        await self.session.flush()
        return work, version

    async def mark_validated(self, snapshot, *, expected_version):
        """Refresh mutable evidence without changing immutable version rows."""
        author_data = snapshot.metadata.get('user') or {}
        author_id = await self.author(snapshot.author_id or 0, name=snapshot.author_name,
                                      account=author_data.get('account'))
        work = await self.get(snapshot.work_type, snapshot.pixiv_id, lock=True)
        if work is None or work.current_version_no != expected_version or work.type != snapshot.work_type.value:
            raise V10Conflict('Work changed during validation')
        await self.current(work)
        if work.author_id != author_id:
            await self._adjust_count(work.author_id, work.type, -1)
            await self._adjust_count(author_id, work.type, 1)
            work.author_id = author_id
        work.status = 'active'
        work.status_reason = None
        work.last_checked_at = now()
        work.x_restrict = snapshot.x_restrict
        work.is_ai = snapshot.is_ai
        await self._series(work, snapshot)
        await self._link_discovered_members(work)
        await self.session.flush()

    async def mark_status(self, kind, pixiv_id, *, expected_version, status, reason):
        work = await self.get(kind, pixiv_id, lock=True)
        if work is None or work.current_version_no != expected_version:
            raise V10Conflict('Work changed during remote status check')
        work.status = status
        work.status_reason = reason[:1000]
        work.last_checked_at = now()
        await self.session.flush()

    async def chapters(self, series_id):
        return list((await self.session.scalars(select(SeriesMember).where(SeriesMember.series_id == series_id).order_by(SeriesMember.series_order.is_(None), SeriesMember.series_order, SeriesMember.pixiv_work_id))).all())
