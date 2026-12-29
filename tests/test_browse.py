import pytest
from sqlalchemy import select
from app.models.work import PixivWork, SeriesMember
from app.services.cache_service import CacheService
from app.api.browse import browse, chapters
from test_work_identity import archive


@pytest.mark.asyncio
async def test_grouped_pagination_and_search_keep_namespaces(archive):
    async with archive.sessions() as session:
        cache = CacheService(session, archive.client, archive.redis)
        await cache.get_novel(700)
        await cache.get_novel(701)
        await cache.get_novel(702)
        await cache.get_illust(700)
        works = (await session.execute(select(PixivWork))).scalars().all()
        for w in works:
            if w.work_kind == "novel":
                w.title = f"chapter {w.id}"
                w.series_order = int(w.id)
                if w.id == "702":
                    w.series_id = w.series_type = None
        await session.commit()
        kw = dict(page_size=1, kind=None, q=None, author_id=None, tag=None, grouping="all", search_text=False, session=session)
        pages = [await browse(page=i, **kw) for i in (1,2,3)]
        assert all(p["pagination"]["total"] == 3 for p in pages)
        cards = [p["items"][0] for p in pages]
        assert {(x["entity"],x["namespace"],x["id"]) for x in cards} == {
            ("series","novel","10"), ("series","manga","10"), ("work","novel","702")}
        matched = await browse(page=1, **{**kw,"q":"chapter 701"})
        assert matched["items"][0]["archived_works"] == 2
        assert matched["pagination"]["total"] == 1
        found = await browse(page=1, **{**kw,"q":"novel series"})
        assert found["items"][0]["entity"] == "series"
        session.add(SeriesMember(series_type="novel",series_id="10",work_id="999",series_order=999,status="queued"))
        await session.commit()
        result = await chapters("novel","10",page=1,page_size=50,session=session)
        missing = next(x for x in result["items"] if x["pixiv_id"] == "999")
        assert not missing["accessible"]
        ordered = [x["series_order"] for x in result["items"] if x["series_order"] is not None]
        assert ordered == sorted(ordered)
        assert all(x["pixiv_id"] != "702" or not x["archived"] for x in result["items"])


def test_browse_namespace_uses_string_not_series_enum():
    from sqlalchemy import Enum, String
    from app.api.browse import group_query
    column = group_query().subquery().c.namespace
    assert isinstance(column.type, String)
    assert not isinstance(column.type, Enum)


@pytest.mark.asyncio
async def test_preview_queries_only_first_file_and_chapter_order(archive, caplog):
    from sqlalchemy import event
    from app.models.work import CurrentFile, WorkStatus
    async with archive.sessions() as session:
        cache = CacheService(session, archive.client, archive.redis)
        await cache.get_illust(700)
        await cache.get_illust(701)
        await cache.get_illust(702)
        await cache.get_novel(700)
        first = await session.get(PixivWork, ("illust", "701"))
        first.series_order = 1
        later = await session.get(PixivWork, ("illust", "700"))
        later.series_order = 2
        blocked = await session.get(PixivWork, ("illust", "702"))
        blocked.series_order = 0
        blocked.status = WorkStatus.RESTRICTED
        for i in range(1, 30):
            session.add(CurrentFile(work_kind="illust", work_id="701", page_index=i,
                file_type="image", local_path=str(archive.root / "manga/701/versions/1" / f"{i}.jpg"),
                size_bytes=1))
        await session.commit()

    statements = []
    async with archive.sessions() as session:
        engine = session.bind.sync_engine
        def record(conn, cursor, statement, params, context, executemany):
            statements.append(statement.lower())
        event.listen(engine, "before_cursor_execute", record)
        try:
            caplog.set_level("INFO")
            kw = dict(page=1,page_size=30,kind=None,q=None,author_id=None,tag=None,
                      grouping="all",search_text=False,session=session)
            result = await browse(**kw)
            manga = next(x for x in result["items"] if x["namespace"] == "manga")
            assert manga["cover"]["page_index"] == 0
            assert "/701/" in manga["cover"]["download_url"]
            assert manga["archived_works"] == 3
            assert result["pagination"]["total"] == 2
            assert all("novel_content" not in sql and "raw_meta" not in sql and "caption" not in sql
                       for sql in statements)
            grouped = [sql for sql in statements if "union all" in sql]
            assert len(grouped) == 1 and "join series " not in grouped[0]
            assert "group by works.series_type, works.series_id" in grouped[0]
            assert "group by works.work_kind" not in grouped[0]
            assert "over (" not in grouped[0]
            assert "works.created_at >=" in grouped[0]
            assert all("limit" in branch for branch in grouped[0].split("union all"))
            assert any("limit" in sql and "work_files" in sql and "order by" in sql for sql in statements)
            assert any(r.message == "library_browse_sql" for r in caplog.records)
            empty_page = await browse(**{**kw, "page": 999})
            assert empty_page["items"] == [] and empty_page["pagination"]["total"] == 2
        finally:
            event.remove(engine, "before_cursor_execute", record)
