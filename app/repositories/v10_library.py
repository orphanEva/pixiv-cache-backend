"""Read-only V10 library queries. No remote client or queue dependencies."""
from __future__ import annotations
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.v10 import Author, Work, WorkVersion, WorkVersionFile, Series, SeriesMember, Tag, WorkTagRelation
from app.repositories.v10_archive import namespace, V10Conflict


class LibraryRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _limit(limit):
        if not 1<=limit<=201:  # one internal lookahead row
            raise ValueError('Invalid page size')

    async def works(self, *, kind, standalone=True, author_id=None, search=None, tag=None, tag_id=None, status=None, before_id=None, limit=30):
        """Keyset list by local PK, separating standalone works from chapter browsing.
        No large file columns or per-item queries. Current pointer joined explicitly.
        """
        self._limit(limit)
        ns=namespace(kind)
        stmt=(select(Work,Author.name,WorkVersion.id.label('version_id'))
              .join(Author,Author.id==Work.author_id)
              .join(WorkVersion,and_(WorkVersion.work_id==Work.id,WorkVersion.version_num==Work.current_version_no))
              .where(Work.work_kind==ns, Work.type==kind, WorkVersion.version_token==Work.version_token))
        if standalone:
            stmt=stmt.where(~exists(select(1).select_from(SeriesMember).where(SeriesMember.work_id==Work.id)))
        if author_id is not None:
            stmt=stmt.where(Work.author_id==str(author_id))
        if search:
            if search.isascii() and search.isdecimal():
                stmt=stmt.where(Work.pixiv_id==search)
            else:
                tag_match=exists(select(1).select_from(WorkTagRelation).join(Tag,Tag.id==WorkTagRelation.tag_id).where(
                    WorkTagRelation.work_id==Work.id,or_(Tag.name.contains(search,autoescape=True),Tag.translated_name.contains(search,autoescape=True))))
                stmt=stmt.where(or_(Work.title.contains(search,autoescape=True),Work.caption.contains(search,autoescape=True),Author.name.contains(search,autoescape=True),tag_match))
        if tag is not None:
            stmt=stmt.where(exists(select(1).select_from(WorkTagRelation).join(Tag,Tag.id==WorkTagRelation.tag_id).where(WorkTagRelation.work_id==Work.id,Tag.name==tag)))
        if tag_id is not None:
            stmt=stmt.where(exists(select(1).select_from(WorkTagRelation).where(WorkTagRelation.work_id==Work.id,WorkTagRelation.tag_id==tag_id)))
        if status is not None:
            stmt=stmt.where(Work.status==status)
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
            if search.isascii() and search.isdecimal():
                stmt=stmt.where(Series.pixiv_id==search)
            else:
                stmt=stmt.where(or_(Series.title.contains(search,autoescape=True),Series.caption.contains(search,autoescape=True),Author.name.contains(search,autoescape=True)))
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
        if search:
            stmt=stmt.where(Author.id==search if search.isascii() and search.isdecimal() else or_(Author.name.contains(search,autoescape=True),Author.account.contains(search,autoescape=True)))
        if before_id is not None: stmt=stmt.where(Author.id<str(before_id))
        return list((await self.session.scalars(stmt.order_by(Author.id.desc()).limit(limit))).all())

    async def series_detail(self, kind, pixiv_id, *, after_order=None, after_work_id=None, limit=100):
        if kind not in ('novel','manga'): raise ValueError('Invalid series type')
        s=(await self.session.execute(select(Series,Author.name).join(Author,Author.id==Series.author_id).where(Series.type==kind,Series.pixiv_id==str(pixiv_id)))).one_or_none()
        if s is None:return None
        self._limit(limit)
        stmt=select(SeriesMember,Work.title,Work.status,Work.work_kind).outerjoin(Work,Work.id==SeriesMember.work_id).where(SeriesMember.series_id==s[0].id)
        m=SeriesMember
        if after_work_id is not None:
            if after_order is None:
                stmt=stmt.where(m.series_order.is_(None),m.pixiv_work_id>after_work_id)
            else:
                stmt=stmt.where(or_(m.series_order.is_(None),m.series_order>after_order,
                                    and_(m.series_order==after_order,m.pixiv_work_id>after_work_id)))
        elif after_order is not None:
            raise ValueError('Chapter cursor requires after_work_id')
        chapters=list((await self.session.execute(stmt.order_by(m.series_order.is_(None),m.series_order,m.pixiv_work_id).limit(limit))).all())
        return s,chapters

    async def work_covers(self, version_ids):
        """One bounded query for all visible works in this page, not one per work."""
        if not version_ids:
            return {}
        rows=(await self.session.execute(select(WorkVersionFile.version_id,WorkVersionFile.id)
            .join(WorkVersion,WorkVersion.id==WorkVersionFile.version_id).join(Work,Work.id==WorkVersion.work_id)
            .where(WorkVersionFile.version_id.in_(version_ids),WorkVersionFile.page_index==0,
                   or_(WorkVersionFile.file_type=='cover',and_(Work.work_kind!='novel',WorkVersionFile.file_type=='image')))
            .order_by(WorkVersionFile.version_id,case((WorkVersionFile.file_type=='cover',0),else_=1),WorkVersionFile.id))).all()
        result={}
        for version_id,file_id in rows:
            result.setdefault(version_id,file_id)
        return result

    async def series_covers(self, series_ids):
        """Earliest accessible archived chapter with a registered first-page image.
        Rank only candidates inside the requested series; unknown chapter order last.
        """
        if not series_ids:
            return {}
        f=WorkVersionFile
        ranked=(select(SeriesMember.series_id.label('series_id'),Work.work_kind,Work.pixiv_id,
                WorkVersion.version_num,f.id.label('file_id'),
                func.row_number().over(partition_by=SeriesMember.series_id,
                    order_by=(SeriesMember.series_order.is_(None),SeriesMember.series_order,SeriesMember.pixiv_work_id,
                              case((f.file_type=='cover',0),else_=1),f.id)).label('rn'))
            .select_from(SeriesMember).join(Work,Work.id==SeriesMember.work_id)
            .join(WorkVersion,and_(WorkVersion.work_id==Work.id,WorkVersion.version_num==Work.current_version_no,
                                  WorkVersion.version_token==Work.version_token))
            .join(f,and_(f.version_id==WorkVersion.id,f.page_index==0,or_(f.file_type=='cover',and_(Work.work_kind!='novel',f.file_type=='image'))))
            .where(SeriesMember.series_id.in_(series_ids),Work.status.in_(('active','unavailable','error')))).subquery()
        rows=(await self.session.execute(select(ranked).where(ranked.c.rn==1))).all()
        return {r.series_id:(r.work_kind,r.pixiv_id,r.version_num,r.file_id) for r in rows}

    async def author(self, author_id):
        return await self.session.get(Author,str(author_id))

    async def tags(self, *, search=None, after_id=None, limit=30):
        self._limit(limit)
        stmt=select(Tag.id,Tag.name,Tag.translated_name)
        if search:
            stmt=stmt.where(or_(Tag.name.contains(search,autoescape=True),Tag.translated_name.contains(search,autoescape=True)))
        if after_id is not None:
            stmt=stmt.where(Tag.id>after_id)
        page=stmt.order_by(Tag.id).limit(limit).subquery()
        # Count only the returned tag IDs, using idx_tag_work; no global relation sort.
        count=select(func.count()).select_from(WorkTagRelation).where(WorkTagRelation.tag_id==page.c.id).correlate(page).scalar_subquery()
        return list((await self.session.execute(select(page,count.label('works')).order_by(page.c.id))).mappings().all())
