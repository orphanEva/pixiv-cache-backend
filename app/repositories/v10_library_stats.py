"""Read-only aggregates. Logical registered size is not physical compressed storage."""
from sqlalchemy import case, func, select
from app.models.v10 import Author, Series, SeriesMember, Tag, Work, WorkVersion, WorkVersionFile

KINDS = ('novel', 'illust', 'manga', 'ugoira')
STATUSES = ('active', 'deleted', 'private', 'unavailable', 'auth_required', 'error')


class LibraryStatsRepository:
    def __init__(self, session):
        self.session = session

    async def overview(self):
        s = self.session
        works = dict.fromkeys(KINDS, 0)
        states = dict.fromkeys(STATUSES, 0)
        chapters = dict.fromkeys(KINDS, 0)
        for kind, status, n in (await s.execute(select(Work.type, Work.status, func.count())
                .group_by(Work.type, Work.status))).all():
            works[kind] += int(n)
            states[status] += int(n)
        # Distinct local work ID: a work may appear in multiple member rows.
        for kind, n in (await s.execute(select(Work.type, func.count(func.distinct(Work.id)))
                .select_from(SeriesMember).join(Work, Work.id == SeriesMember.work_id)
                .group_by(Work.type))).all():
            chapters[kind] = int(n)
        series = dict.fromkeys(('novel', 'manga'), 0)
        for kind, n in (await s.execute(select(Series.type, func.count()).group_by(Series.type))).all():
            series[kind] = int(n)
        return dict(works_total=sum(works.values()), works_by_type=works, works_by_status=states,
                    standalone_by_type={k: works[k]-chapters[k] for k in KINDS},
                    chapters_by_type=chapters, series_by_type=series, series=sum(series.values()),
                    authors=int(await s.scalar(select(func.count()).select_from(Author).where(Author.id!='0'))),
                    tags=int(await s.scalar(select(func.count()).select_from(Tag))),
                    versions=int(await s.scalar(select(func.count()).select_from(WorkVersion))))

    async def storage(self):
        s = self.session
        f = WorkVersionFile
        current = (WorkVersion.version_num == Work.current_version_no) & (WorkVersion.version_token == Work.version_token)
        total, size, current_n, current_size = (await s.execute(select(
            func.count(f.id), func.coalesce(func.sum(f.file_size), 0),
            func.coalesce(func.sum(case((current, 1), else_=0)), 0),
            func.coalesce(func.sum(case((current, f.file_size), else_=0)), 0))
            .select_from(f).join(WorkVersion, WorkVersion.id == f.version_id)
            .join(Work, Work.id == WorkVersion.work_id))).one()
        return dict(registered_files=int(total), registered_original_bytes=int(size),
                    current_files=int(current_n), current_original_bytes=int(current_size),
                    historical_files=int(total-current_n), historical_original_bytes=int(size-current_size),
                    size_basis='registered_original_bytes_not_physical_disk_usage')
