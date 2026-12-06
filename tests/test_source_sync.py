from __future__ import annotations

import pytest

from app.models.work import WorkType
from app.schemas.pixiv import DiscoveredWork, DiscoveryPage
from app.services.source_sync import SourceSyncService


class FakeArchiveQueue:
    def __init__(self):
        self.jobs = []

    async def enqueue(
        self,
        kind,
        pixiv_id,
        *,
        force_refresh=True,
        source_id=None,
        source_ids=None,
        display_metadata=None,
    ):
        self.jobs.append((kind, pixiv_id, force_refresh, source_id))
        return {"job_id": str(pixiv_id)}


@pytest.mark.asyncio
async def test_incremental_scan_stops_at_previous_frontier():
    service = SourceSyncService(None, None, None)
    queue = FakeArchiveQueue()
    service.archive_queue = queue

    pages = {
        None: DiscoveryPage(
            items=[
                DiscoveredWork(pixiv_id=5, work_type=WorkType.ILLUST),
                DiscoveredWork(pixiv_id=4, work_type=WorkType.MANGA),
            ],
            next_params={"offset": 30},
        ),
        30: DiscoveryPage(
            items=[
                DiscoveredWork(pixiv_id=3, work_type=WorkType.UGOIRA),
                DiscoveredWork(pixiv_id=2, work_type=WorkType.ILLUST),
            ],
            next_params=None,
        ),
    }

    async def fetch(params):
        return pages[None if params is None else params["offset"]]

    result = await service._scan(fetch, {"3"}, full=False, source_id=77)
    assert result["frontier"] == ["5", "4"]
    assert result["discovered"] == 2
    assert result["pages"] == 2
    assert result["stopped_at_frontier"] is True
    assert queue.jobs == [
        (WorkType.ILLUST, 5, True, 77),
        (WorkType.ILLUST, 4, True, 77),
    ]


@pytest.mark.asyncio
async def test_full_scan_ignores_frontier_and_archives_all_pages():
    service = SourceSyncService(None, None, None)
    queue = FakeArchiveQueue()
    service.archive_queue = queue

    pages = {
        None: DiscoveryPage(
            items=[
                DiscoveredWork(pixiv_id=5, work_type=WorkType.ILLUST),
                DiscoveredWork(pixiv_id=4, work_type=WorkType.MANGA),
            ],
            next_params={"offset": 30},
        ),
        30: DiscoveryPage(
            items=[
                DiscoveredWork(pixiv_id=3, work_type=WorkType.UGOIRA),
                DiscoveredWork(pixiv_id=2, work_type=WorkType.ILLUST),
            ],
            next_params=None,
        ),
    }

    async def fetch(params):
        return pages[None if params is None else params["offset"]]

    result = await service._scan(fetch, {"3"}, full=True, source_id=88)
    assert result["discovered"] == 4
    assert result["stopped_at_frontier"] is False
    assert [job[1] for job in queue.jobs] == [5, 4, 3, 2]
    assert all(job[0] == WorkType.ILLUST for job in queue.jobs)
    assert all(job[3] == 88 for job in queue.jobs)


@pytest.mark.asyncio
async def test_novel_discovery_keeps_novel_archive_kind():
    service = SourceSyncService(None, None, None)
    queue = FakeArchiveQueue()
    service.archive_queue = queue

    async def fetch(params):
        return DiscoveryPage(
            items=[
                DiscoveredWork(pixiv_id=101, work_type=WorkType.NOVEL),
                DiscoveredWork(pixiv_id=100, work_type=WorkType.NOVEL),
            ],
            next_params=None,
        )

    result = await service._scan(fetch, set(), full=False, source_id=99)
    assert result["frontier"] == ["101", "100"]
    assert queue.jobs == [
        (WorkType.NOVEL, 101, True, 99),
        (WorkType.NOVEL, 100, True, 99),
    ]

@pytest.mark.asyncio
@pytest.mark.parametrize("typed_error", [False, True])
async def test_missing_bookmark_series_does_not_abort_page(typed_error):
    import httpx
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from app.core.errors import PixivNotFoundError

    request = httpx.Request("GET", "https://www.pixiv.net/ajax/illust/101")
    error = (PixivNotFoundError("missing") if typed_error else
             httpx.HTTPStatusError("missing", request=request,
                                   response=httpx.Response(404, request=request)))
    client = SimpleNamespace(detect_series=AsyncMock(side_effect=[error, None]))
    service = SourceSyncService(None, client, None)
    service.archive_queue = FakeArchiveQueue()

    async def fetch(params):
        return DiscoveryPage(items=[
            DiscoveredWork(pixiv_id=101, work_type=WorkType.MANGA),
            DiscoveredWork(pixiv_id=102, work_type=WorkType.NOVEL),
        ], next_params=None)

    result = await service._scan(fetch, set(), full=True, expand_series=True)
    assert result["complete"] is True
    assert client.detect_series.await_count == 2
    assert len(service.archive_queue.jobs) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 503])
async def test_series_detection_propagates_non_404(status):
    import httpx
    from unittest.mock import AsyncMock
    from types import SimpleNamespace

    request = httpx.Request("GET", "https://www.pixiv.net/ajax/illust/101")
    error = httpx.HTTPStatusError("upstream", request=request,
                                 response=httpx.Response(status, request=request))
    client = SimpleNamespace(detect_series=AsyncMock(side_effect=error))
    service = SourceSyncService(None, client, None)
    with pytest.raises(httpx.HTTPStatusError):
        await service._expand_bookmark_series(
            DiscoveredWork(pixiv_id=101, work_type=WorkType.MANGA), 1, set(), 21600)


@pytest.mark.asyncio
async def test_followed_authors_deduplicate_skip_self_and_resume(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.models.work import SyncRestrict, SyncSourceType

    client = SimpleNamespace(discover_followed_authors=AsyncMock(side_effect=[
        ([1, 2, 2], {"offset": 30}),
        ([2, 3], None),
    ]))
    session = SimpleNamespace(commit=AsyncMock())
    service = SourceSyncService(session, client, None)
    monkeypatch.setattr(service.settings, "sync_max_pages_per_run", 1)
    monkeypatch.setattr(service.settings, "sync_page_delay_seconds", 0)
    seen = set()

    async def ensure(author_id, **kwargs):
        new = author_id not in seen
        seen.add(author_id)
        return None, new

    monkeypatch.setattr(service, "_ensure_author_subscription", ensure)
    monkeypatch.setattr(service, "_record_author_relation", AsyncMock())
    source = SimpleNamespace(
        id=10, source_type=SyncSourceType.FOLLOWED_AUTHORS,
        remote_user_id="self", account_id="1", restrict_mode=SyncRestrict.PUBLIC,
        include_illust=True, include_novel=True, interval_seconds=21600,
        scan_state_json=None, last_success_at=None,
    )
    first = await service._run_followed_authors_source(source, 1)
    assert first["complete"] is False
    assert first["created_subscriptions"] == 1
    assert source.scan_state_json["next_params"] == {"offset": 30}
    assert source.last_success_at is None

    second = await service._run_followed_authors_source(source, 1)
    assert second["complete"] is True
    assert second["created_subscriptions"] == 1
    assert second["existing_subscriptions"] == 1
    assert seen == {2, 3}
    assert source.scan_state_json is None
    assert source.last_success_at is not None
    assert client.discover_followed_authors.await_args.args == (1, "public", {"offset": 30})


@pytest.mark.asyncio
async def test_author_cooldown_preserves_last_success(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from datetime import timedelta
    from app.models.work import SyncSourceType
    from app.services.cache_service import now_utc

    service = SourceSyncService(SimpleNamespace(commit=AsyncMock()), None, None)
    monkeypatch.setattr(service, "_bind_self_account", AsyncMock(return_value=None))
    last_success = now_utc() - timedelta(hours=2)
    source = SimpleNamespace(id=20, source_type=SyncSourceType.AUTHOR,
                             scan_state_json=None, last_success_at=last_success)
    result = await service.run_source(source)
    assert result["reason"] == "author_cooldown"
    assert source.last_success_at == last_success
    assert source.next_run_at == last_success + timedelta(days=1)


@pytest.mark.asyncio
async def test_existing_author_subscription_is_reused_even_when_disabled():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    existing = SimpleNamespace(id=5, enabled=False)
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: existing)),
        add=Mock(), flush=AsyncMock(),
    )
    service = SourceSyncService(session, None, None)
    subscription, created = await service._ensure_author_subscription(
        42, include_illust=True, include_novel=True, interval=21600)
    assert subscription is existing and not created
    assert existing.enabled is False
    session.add.assert_not_called()
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_author_graph_scans_bookmarks_and_follows_skips_self_and_resumes(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.models.work import SyncSourceType

    client = SimpleNamespace(
        discover_bookmark_illusts=AsyncMock(return_value=DiscoveryPage(items=[
            DiscoveredWork(pixiv_id=100, work_type=WorkType.ILLUST, author_id=10),
            DiscoveredWork(pixiv_id=101, work_type=WorkType.ILLUST, author_id=20),
            DiscoveredWork(pixiv_id=102, work_type=WorkType.ILLUST, author_id=20),
        ])),
        discover_author_following=AsyncMock(return_value=([10, 20, 30], None)),
    )
    service = SourceSyncService(SimpleNamespace(commit=AsyncMock()), client, None)
    monkeypatch.setattr(service.settings, "author_graph_from_bookmarks", True)
    monkeypatch.setattr(service.settings, "author_graph_from_following", True)
    monkeypatch.setattr(service.settings, "sync_page_delay_seconds", 0)
    discover = AsyncMock(return_value=True)
    archive = AsyncMock(return_value=(3, 0))
    monkeypatch.setattr(service, "_discover_related_author", discover)
    monkeypatch.setattr(service, "_queue_works", archive)
    source = SimpleNamespace(id=5, source_type=SyncSourceType.AUTHOR,
                             author_graph_depth=1, include_illust=True, include_novel=False)
    state = {"lanes": {}}
    first = await service._scan_author_relations(source, 10, state, page_budget=1)
    assert first["complete"] is False
    assert first["archive_jobs"] == 3
    discover.assert_awaited_once_with(10, 20, "bookmark", 2, source)
    archive.assert_awaited_once()
    client.discover_author_following.assert_not_awaited()

    second = await service._scan_author_relations(source, 10, state, page_budget=1)
    assert second["complete"] is True
    assert client.discover_bookmark_illusts.await_count == 1
    assert [(call.args[1], call.args[2]) for call in discover.await_args_list] == [
        (20, "bookmark"), (20, "follow_public"), (30, "follow_public")]


@pytest.mark.asyncio
async def test_author_daily_budget_does_not_create_source(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from app.services.source_sync import AuthorDiscoveryBudgetExhausted

    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[
            SimpleNamespace(scalar_one_or_none=lambda: None),
            SimpleNamespace(scalar_one=lambda: 100),
        ]),
        add=Mock(),
    )
    service = SourceSyncService(session, None, None)
    monkeypatch.setattr(service.settings, "author_graph_max_new_per_day", 100)
    with pytest.raises(AuthorDiscoveryBudgetExhausted):
        await service._ensure_author_subscription(
            42, include_illust=True, include_novel=True, interval=86400)
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_followed_author_budget_defers_without_losing_cursor(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.models.work import SyncSourceType, SyncRestrict
    from app.services.source_sync import AuthorDiscoveryBudgetExhausted

    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
    client = SimpleNamespace(discover_followed_authors=AsyncMock(return_value=([42], {"offset": 60})))
    service = SourceSyncService(session, client, None)
    monkeypatch.setattr(service, "_bind_self_account", AsyncMock(return_value="1"))
    monkeypatch.setattr(service, "_discover_related_author", AsyncMock(side_effect=AuthorDiscoveryBudgetExhausted()))
    source = SimpleNamespace(
        id=5, source_type=SyncSourceType.FOLLOWED_AUTHORS, remote_user_id="self",
        account_id="1", restrict_mode=SyncRestrict.PUBLIC,
        scan_state_json={"mode": "followed_authors", "next_params": {"offset": 30}},
        last_success_at=None, include_illust=True, include_novel=True, interval_seconds=21600)
    result = await service.run_source(source)
    assert result["reason"] == "author_daily_budget"
    assert result["complete"] is False
    assert source.scan_state_json["next_params"] == {"offset": 30}
    assert source.last_success_at is None
    session.rollback.assert_not_awaited()
