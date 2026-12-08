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
