from datetime import datetime, timedelta

import pytest

from app.api.browse import browse
from app.models.work import PixivWork, Series, WorkType
from test_work_identity import archive


BASE = datetime(2026, 1, 1)


def _series(sid, kind="novel"):
    return Series(id=str(sid), type=kind, title=f"Series {sid}", author_id="1", author_name="A")


def _work(wid, seconds, sid=None, kind=WorkType.NOVEL, **fields):
    return PixivWork(
        id=str(wid), work_kind="novel" if kind == WorkType.NOVEL else "illust", work_type=kind,
        series_id=str(sid) if sid is not None else None,
        series_type=kind.value if sid is not None else None,
        cached_at=BASE + timedelta(seconds=seconds), version_token="a" * 64, **fields,
    )


async def _page(session, page=1, size=30, grouping="all", **filters):
    options = dict(kind=None, author_id=None, tag=None, q=None, search_text=False)
    options.update(filters)
    return await browse(page=page, page_size=size, grouping=grouping, session=session, **options)


@pytest.mark.parametrize("size", [30, 60])
@pytest.mark.parametrize("newest", ["work", "series"])
async def test_no_quota_on_first_or_second_page(archive, size, newest):
    async with archive.sessions() as session:
        n = 2 * size
        session.add_all(_series(i) for i in range(1, n + 1))
        await session.flush()
        for i in range(1, n + 1):
            session.add(_work(i, i + (n if newest == "work" else 0)))
            session.add(_work(1000 + i, i + (n if newest == "series" else 0), sid=i))
        await session.commit()

        for page in (1, 2):
            result = await _page(session, page, size)
            assert result["pagination"] == dict(page=page, page_size=size, total=2 * n, pages=4)
            first = n - (page - 1) * size
            assert [(x["entity"], x["id"]) for x in result["items"]] == [
                (newest, str(i)) for i in range(first, first - size, -1)]


async def test_collapse_before_limiting_and_keep_all_boundary_ties(archive):
    async with archive.sessions() as session:
        session.add_all([_series(10), _series(10, "manga")])
        await session.flush()
        # A burst of chapters must not crowd other cards off the page.
        session.add_all(_work(1000 + i, i, sid=10) for i in range(65))
        session.add(_work(900, 1, sid=10, kind=WorkType.MANGA))
        # Same timestamp across three pages, with overlapping namespace IDs.
        ids = [str(i) for i in range(1, 35)]
        for kind in (WorkType.NOVEL, WorkType.ILLUST):
            session.add_all(_work(i, 1, kind=kind) for i in ids)
        await session.commit()

        expected = [("series", "novel", "10"), ("series", "manga", "10")]
        expected += [("work", ns, i) for ns in ("illust", "novel") for i in sorted(ids)]
        for size in (30, 60):
            pages = [await _page(session, p, size) for p in range(1, 5)]
            assert all(p["pagination"]["total"] == len(expected) for p in pages)
            assert pages[-1]["items"] == []
            cards = [item for p in pages for item in p["items"]]
            assert [(x["entity"], x["namespace"], x["id"]) for x in cards] == expected
            assert cards[0]["recent"] == BASE + timedelta(seconds=64)
            assert cards[0]["archived_works"] == 65


async def test_empty_short_and_filtered_branches(archive):
    async with archive.sessions() as session:
        assert await _page(session) == {"items": [], "pagination": dict(page=1, page_size=30, total=0, pages=0)}
        session.add(_series(1))
        await session.flush()
        session.add_all([_work(1, 5, sid=1, author_id="42"), _work(2, 10, sid=1)])
        await session.flush()
        assert (await _page(session))["pagination"]["total"] == 1
        assert (await _page(session, grouping="standalone"))["items"] == []
        session.add(_work(3, 7, author_id="42"))
        await session.commit()

        for grouping, ids in [("all", ["1", "3"]), ("series", ["1"]), ("standalone", ["3"])]:
            result = await _page(session, grouping=grouping)
            assert [x["id"] for x in result["items"]] == ids
            empty = await _page(session, 2, grouping=grouping)
            assert empty["items"] == [] and empty["pagination"]["total"] == len(ids)

        matched = await _page(session, author_id="42")
        assert [x["id"] for x in matched["items"]] == ["3", "1"]
        assert matched["items"][1]["recent"] == BASE + timedelta(seconds=5)
        assert matched["items"][1]["archived_works"] == 2
        assert (await _page(session, 2, author_id="42"))["pagination"]["total"] == 2
