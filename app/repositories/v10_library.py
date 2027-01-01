"""Read-only V10 library queries. No remote client or queue dependencies."""
from __future__ import annotations
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.v10 import Author, Work, WorkVersion, WorkVersionFile, Series, SeriesMember, Tag, WorkTagRelation
from app.repositories.v10_archive import namespace, V10Conflict


class LibraryRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _limit(limit):
        if not 1<=limit<=200:
            raise ValueError('Invalid page size')

    async def works(self, *, kind, standalone=True, author_id=None, search=None, tag=None, before_id=None, limit=30):
        """Keyset list by local PK, separating standalone works from chapter browsing.
        No large file columns or per-item queries. Current pointer joined explicitly.
        """
        self._limit(limit)
        ns=namespace(kind)
        stmt=(select(Work,Author.name,WorkVersion.id.label('version_id'))
              .join(Author,Author.id==Work.author_id)
              .join(WorkVersion,and_(WorkVersion.work_id==Work.id,WorkVersion.version_num==Work.current_version_no))
              .where(Work.work_kind==ns))
        if kind not in ('illust','novel'):
            stmt=stmt.where(Work.type==kind)
        if standalone:
            stmt=stmt.where(~exists(select(1).select_from(SeriesMember).where(SeriesMember.work_id==Work.id)))
        if author_id is not None:
            stmt=stmt.where(Work.author_id==str(author_id))
        if search:
            conditions=[Work.title.contains(search,autoescape=True),Work.caption.contains(search,autoescape=True),Author.name.contains(search,autoescape=True),exists(select(1).select_from(WorkTagRelation).join(Tag,Tag.id==WorkTagRelation.tag_id).where(WorkTagRelation.work_id==Work.id,Tag.name.contains(search,autoescape=True)))]
            if search.isdigit(): conditions.append(Work.pixiv_id==search)
            stmt=stmt.where(or_(*conditions))
        if tag:
            stmt=stmt.where(exists(select(1).select_from(WorkTagRelation).join(Tag,Tag.id==WorkTagRelation.tag_id).where(WorkTagRelation.work_id==Work.id,Tag.name==tag)))
        if before_id is not None:
            stmt=stmt.where(Work.id<before_id)
        return list((await self.session.execute(stmt.order_by(Work.id.desc()).limit(limit))).all())

    async def series(self, *, kind, author_id=None, search=None, before_id=None, limit=30):
        self._limit(limit)
        if kind not in ('novel','manga'):
            raise ValueError('Invalid series type')
        stmt=select(Series,Author.name).join(Author,Author.id==Series.author_id).where(Series.type==kind)
        if author_id is not None: stmt=stmt.where(Series.author_id==str(author_id))
        if search:
            terms=[Series.title.contains(search,autoescape=True),Series.caption.contains(search,autoescape=True),Author.name.contains(search,autoescape=True)]
            if search.isdigit(): terms.append(Series.pixiv_id==search)
            stmt=stmt.where(or_(*terms))
        if before_id is not None: stmt=stmt.where(Series.id<before_id)
        return list((await self.session.execute(stmt.order_by(Series.id.desc()).limit(limit))).all())

    async def detail(self, kind, pixiv_id, *, version_no=None):
        version_cond=(WorkVersion.version_num==Work.current_version_no if version_no is None else WorkVersion.version_num==version_no)
        stmt=(select(Work,Author.name,WorkVersion).join(Author,Author.id==Work.author_id)
              .join(WorkVersion,and_(WorkVersion.work_id==Work.id,version_cond))
              .where(Work.work_kind==namespace(kind),Work.pixiv_id==str(pixiv_id)))
        row=(await self.session.execute(stmt)).one_or_none()
        if row is not None and version_no is None and row[0].version_token!=row[2].version_token:
            raise V10Conflict('Current version token mismatch')
        return row

    async def assets(self, version_id):
        return list((await self.session.scalars(select(WorkVersionFile).where(WorkVersionFile.version_id==version_id).order_by(WorkVersionFile.page_index,WorkVersionFile.id))).all())

    async def history(self, kind, pixiv_id, *, before_version=None, limit=30):
        self._limit(limit)
        stmt=(select(WorkVersion).join(Work,Work.id==WorkVersion.work_id).where(Work.work_kind==namespace(kind),Work.pixiv_id==str(pixiv_id)))
        if before_version is not None: stmt=stmt.where(WorkVersion.version_num<before_version)
        return list((await self.session.scalars(stmt.order_by(WorkVersion.version_num.desc()).limit(limit))).all())

    async def registered_media(self, kind, pixiv_id, version_no, file_id):
        stmt=(select(Work,WorkVersion,WorkVersionFile).join(WorkVersion,WorkVersion.work_id==Work.id)
              .join(WorkVersionFile,WorkVersionFile.version_id==WorkVersion.id)
              .where(Work.work_kind==namespace(kind),Work.pixiv_id==str(pixiv_id),WorkVersion.version_num==version_no,WorkVersionFile.id==file_id))
        return (await self.session.execute(stmt)).one_or_none()

    async def authors(self, *, before_id=None, search=None, limit=30):
        self._limit(limit)
        stmt=select(Author)
        if search: stmt=stmt.where(or_(Author.name.contains(search,autoescape=True),Author.id==search))
        if before_id is not None: stmt=stmt.where(Author.id<str(before_id))
        return list((await self.session.scalars(stmt.order_by(Author.id.desc()).limit(limit))).all())

    async def series_detail(self, kind, pixiv_id):
        if kind not in ('novel','manga'): raise ValueError('Invalid series type')
        s=(await self.session.execute(select(Series,Author.name).join(Author,Author.id==Series.author_id).where(Series.type==kind,Series.pixiv_id==str(pixiv_id)))).one_or_none()
        if s is None:return None
        chapters=list((await self.session.execute(select(SeriesMember,Work.title,Work.status,Work.work_kind).outerjoin(Work,Work.id==SeriesMember.work_id).where(SeriesMember.series_id==s[0].id).order_by(SeriesMember.series_order.is_(None),SeriesMember.series_order,SeriesMember.pixiv_work_id))).all())
        return s,chapters
