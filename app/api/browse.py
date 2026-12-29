"""Read-only local browsing; aggregation precedes pagination."""
import logging
import time
from math import ceil
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import String, and_, cast, exists, func, literal, or_, select, true, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only, raiseload

from app.core.security import cache_read_allowed
from app.db.session import get_session
from app.models.work import CurrentFile as F, PixivWork as W, Series as S, SeriesMember as M, Tag, WorkTagRelation as WT, WorkType
from app.services.library_service import LibraryService

router = APIRouter(prefix="/api/library", tags=["browse"])


def pagination(page, page_size, total):
    return dict(page=page, page_size=page_size, total=total, pages=ceil(total / page_size))


def group_query(kind=None, q=None, author_id=None, tag=None, grouping="all", search_text=False):
    """One row per standalone work or series with its latest matching member."""
    shared = []
    if kind:
        shared.append(W.work_type == kind)
    if author_id:
        shared.append(W.author_id == author_id)
    if tag:
        shared.append(exists(select(1).select_from(WT).join(Tag, Tag.id == WT.tag_id)
            .where(WT.work_kind == W.work_kind, WT.work_id == W.id, Tag.name == tag)))
    text_match = []
    if q:
        text_match = [W.title.contains(q, autoescape=True), W.author_name.contains(q, autoescape=True),
                      W.caption.contains(q, autoescape=True)]
        if search_text:
            text_match.append(W.novel_content.contains(q, autoescape=True))
    branches = []
    if grouping in ("all", "standalone"):
        # (work_kind, id) is the primary key and tag filtering uses EXISTS,
        # so there is no join fan-out to group away on this branch.
        branches.append(select(literal("work").label("entity"),
            # The two source ENUM domains differ (novel/manga vs novel/illust);
            # plain strings avoid enum result processing rejecting a valid
            # standalone illustration on MySQL.
            cast(W.work_kind, String(16)).label("namespace"),
            W.id.label("identifier"), W.cached_at.label("recent"))
            .select_from(W).where(W.series_id.is_(None), *shared, *text_match))
    if grouping in ("all", "series"):
        branch = (select(literal("series").label("entity"),
            cast(W.series_type, String(16)).label("namespace"),
            W.series_id.label("identifier"), func.max(W.cached_at).label("recent"))
            .select_from(W).where(W.series_id.is_not(None), *shared)
            .group_by(W.series_type, W.series_id))
        if q:
            # Only a series member can match the series title; keeping the
            # join out of the standalone branch preserves its index-only scan.
            branch = branch.outerjoin(S, and_(S.id == W.series_id, S.type == W.series_type))\
                .where(or_(*text_match, S.title.contains(q, autoescape=True)))
        branches.append(branch)
    return branches[0] if len(branches) == 1 else union_all(*branches)


def _recent_first(statement):
    c = statement.selected_columns
    return statement.order_by(c.recent.desc(), c.entity, c.namespace, c.identifier)


def _recent_page(page, page_size, *, include_series):
    """Unfiltered pages with standalone works: bound the merge, not the counts."""
    end = page * page_size
    # chk_work_series_pair makes both predicates equivalent to series_id IS NULL.
    # The pair lets idx_library_browse supply the newest timestamps in reverse.
    works = group_query(grouping="standalone").where(W.series_type.is_(None))
    newest = (works.with_only_columns(W.cached_at.label("recent"))
              .order_by(W.cached_at.desc()).limit(end).subquery())
    # Include every tie at the boundary before applying the string tie-breaks.
    # MIN also works when the standalone branch has fewer than `end` rows.
    cutoff = select(func.min(newest.c.recent)).scalar_subquery()
    ordered = _recent_first(works.where(W.cached_at >= cutoff))
    total = func.count(W.cached_at)  # NOT NULL; covered by the same index.
    if include_series:
        series = group_query(grouping="series").cte("series_groups")
        total = total + select(func.count()).select_from(series).scalar_subquery()
        # Anything beyond rank `end` in either branch already has `end` cards
        # ahead of it globally. Neither branch gets a quota on the final page.
        top_works = ordered.limit(end).subquery()
        top_series = _recent_first(select(series)).limit(end).subquery()
        candidates = union_all(select(top_works), select(top_series)).subquery()
        ordered = _recent_first(select(candidates))

    # One statement keeps the exact count and page on the same snapshot. The
    # count row survives even when the requested page is beyond the last card.
    totals = works.with_only_columns(total.label("total")).subquery()
    cards = ordered.offset(end - page_size).limit(page_size).subquery()
    return _recent_first(select(cards, totals.c.total).select_from(totals).outerjoin(cards, true()))


COVER_TYPES = ("image", "cover", "novel_cover", "thumbnail")
# Keep the SQL prefilter in sync with cache_read_allowed. The actual media
# URL is still validated by LibraryService._file and the media endpoint.
READABLE = ("active", "unavailable", "error")


@router.get("/browse")
async def browse(page: int = Query(1, ge=1), page_size: int = Query(30, ge=1, le=60),
                 kind: WorkType | None = Query(None, alias="type"),
                 q: str | None = Query(None, max_length=255), author_id: str | None = Query(None),
                 tag: str | None = Query(None, max_length=128),
                 grouping: Literal["all", "series", "standalone"] = "all",
                 search_text: bool = False, session: AsyncSession = Depends(get_session)):
    async def measured(phase, statement):
        started = time.monotonic()
        try:
            return await session.execute(statement)
        finally:
            logging.getLogger(__name__).info("library_browse_sql", extra={
                "phase": phase, "duration_ms": round((time.monotonic() - started) * 1000, 2),
            })

    if grouping != "series" and not (kind or q or author_id or tag):
        statement = _recent_page(page, page_size, include_series=grouping == "all")
        rows = (await measured("page_groups", statement)).mappings().all()
        total = rows[0]["total"]
        if rows[0]["entity"] is None:  # Count-only row from the left join.
            rows = []
    else:
        # Don't run expensive text/tag filters twice for the page and count.
        groups = group_query(kind, q, author_id, tag, grouping, search_text).subquery()
        statement = _recent_first(select(groups, func.count().over().label("total")))
        rows = (await measured("page_groups", statement.offset((page-1)*page_size)
            .limit(page_size))).mappings().all()
        total = rows[0]["total"] if rows else (
            (await measured("total_count", select(func.count()).select_from(groups))).scalar_one()
            if page > 1 else 0)
    keys = [(r["namespace"], r["identifier"]) for r in rows if r["entity"] == "work"]
    series_keys = [(r["namespace"], r["identifier"]) for r in rows if r["entity"] == "series"]
    series = {}
    counts = {}
    representatives = {}
    if series_keys:
        # Pick an accessible archived chapter in chapter order, independent
        # of the search match and numeric/lexical Pixiv IDs. Skip chapters
        # without an eligible file; no remote calls or full chapter loads.
        candidate = aliased(W)
        has_cover = exists(select(1).select_from(F).where(
            F.work_kind == candidate.work_kind, F.work_id == candidate.id,
            F.file_type.in_(COVER_TYPES), or_(candidate.work_kind != "novel", F.file_type != "image")))
        first = (select(candidate.id).where(candidate.series_type == S.type,
            candidate.series_id == S.id, candidate.status.in_(READABLE), has_cover)
            .order_by(candidate.series_order.is_(None), candidate.series_order, candidate.id)
            .limit(1).correlate(S).scalar_subquery())
        series_rows = (await measured("series_metadata", select(S, first.label("first_id"))
            .options(load_only(S.type, S.id, S.title, S.author_id, S.author_name,
                S.published_total, S.is_completed, raiseload=True))
            .where(tuple_(S.type, S.id).in_(series_keys)))).all()
        for item, first_id in series_rows:
            k = (item.type, item.id)
            series[k] = item
            if first_id is not None:
                representatives[k] = ("novel" if item.type == "novel" else "illust", first_id)
        counts = {(t, i): n for t, i, n in (await measured("series_counts",
            select(W.series_type, W.series_id, func.count()).where(tuple_(W.series_type, W.series_id).in_(series_keys))
            .group_by(W.series_type, W.series_id))).all()}

    keys = list(set(keys + list(representatives.values())))
    works = {}
    covers = {}
    if keys:
        # Strict projection: neither novel body, caption, raw JSON nor
        # relationship collections are loaded. One indexed LIMIT 1 per work.
        f = aliased(F)
        first_file = (select(f.id).where(f.work_kind == W.work_kind, f.work_id == W.id,
            f.file_type.in_(COVER_TYPES), or_(W.work_kind != "novel", f.file_type != "image"), W.status.in_(READABLE))
            .order_by(f.page_index, f.file_type).limit(1).correlate(W).scalar_subquery())
        data = (await measured("work_metadata_and_covers", select(W, F)
            .outerjoin(F, F.id == first_file)
            .options(load_only(W.work_kind, W.id, W.work_type, W.status, W.title,
                W.author_id, W.author_name, W.page_count, W.current_version_no, raiseload=True),
                raiseload(W.current_files),
                load_only(F.id, F.page_index, F.file_type, F.local_path, F.size_bytes, F.sha256, raiseload=True))
            .where(tuple_(W.work_kind, W.id).in_(keys)))).all()
        for work, file in data:
            k = (work.work_kind, work.id)
            works[k] = work
            if file is not None:
                covers[k] = file

    service = LibraryService(session)
    items = []
    for r in rows:
        key = (r["namespace"], r["identifier"])
        is_series = r["entity"] == "series"
        s = series.get(key) if is_series else None
        work_key = representatives.get(key) if is_series else key
        w = works.get(work_key)
        if (is_series and not s) or (not is_series and not w):
            continue
        accessible = bool(w and cache_read_allowed(w.status.value))
        cover = None
        f = covers.get(work_key)
        if accessible and f is not None:
            candidate = service._file(w, f, w.current_version_no, accessible=True, include_path=False).model_dump()
            if candidate["download_url"]:
                cover = candidate
        items.append(dict(entity=r["entity"], id=r["identifier"], namespace=r["namespace"],
            type=s.type if s else w.work_type.value, title=s.title if s else w.title,
            author_id=s.author_id if s else w.author_id, author_name=s.author_name if s else w.author_name,
            pixiv_id=w.id if not s else None, status=w.status.value if not s else None,
            accessible=accessible if not s else None, page_count=w.page_count if not s else None,
            archived_works=counts.get((s.type,s.id),0) if s else None,
            published_total=s.published_total if s else None, is_completed=s.is_completed if s else None,
            cover=cover, recent=r["recent"]))
    return dict(items=items, pagination=pagination(page,page_size,total))


@router.get("/series/{series_type}/{series_id}/chapters")
async def chapters(series_type: Literal["novel","manga"], series_id: str,
                   page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=100),
                   session: AsyncSession = Depends(get_session)):
    s = await session.get(S, (series_id, series_type))
    if s is None:
        raise HTTPException(404, "Archived series not found")
    namespace = "novel" if series_type == "novel" else "illust"
    # Include known but unarchived members and older archives without member rows.
    member_filter = (M.series_type == series_type, M.series_id == series_id)
    work_filter = (W.series_type == series_type, W.series_id == series_id, W.work_kind == namespace)
    member_rows = select(M.work_id.label("id"), func.coalesce(M.series_order, W.series_order).label("position"),
        W.title.label("title"), W.status.label("work_status"), M.status.label("archive_status"),
        W.id.label("archived_id")).select_from(M).outerjoin(W,
        and_(W.id == M.work_id, *work_filter)).where(*member_filter)
    extra = select(W.id.label("id"), W.series_order.label("position"), W.title.label("title"),
        W.status.label("work_status"), literal("archived").label("archive_status"),
        W.id.label("archived_id")).where(*work_filter, ~exists(select(1).where(*member_filter,M.work_id==W.id)))
    all_rows = union_all(member_rows, extra).subquery()
    total = (await session.execute(select(func.count()).select_from(all_rows))).scalar_one()
    rows = (await session.execute(select(all_rows).order_by(all_rows.c.position.is_(None), all_rows.c.position,
            all_rows.c.id).offset((page-1)*page_size).limit(page_size))).mappings().all()
    items = []
    for r in rows:
        status = r["work_status"]
        value = status.value if hasattr(status, "value") else status
        items.append(dict(pixiv_id=r["id"], type=series_type, series_order=r["position"],
            title=r["title"] or f"作品 #{r['id']}", status=r["archive_status"],
            archived=bool(r["archived_id"]), accessible=bool(r["archived_id"] and cache_read_allowed(value))))
    return dict(items=items,pagination=pagination(page,page_size,total))
