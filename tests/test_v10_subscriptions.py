import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.models.v10 import V10Base
from app.repositories.v10_subscriptions import SubscriptionRepository

@pytest.mark.asyncio
async def test_discovery_one_time_and_defaults():
    engine=create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn: await conn.run_sync(V10Base.metadata.create_all)
        async with async_sessionmaker(engine,expire_on_commit=False)() as session:
            r=SubscriptionRepository(session)
            a=await r.observe_author('1',reason='related_follow')
            assert a.include_novel and a.include_illust and a.related_discovery_state=='not_requested'
            # A user may still disable image syncing before direct follow.
            a.include_illust=False
            await session.flush()
            assert not (await r.observe_author('1',reason='related_follow')).include_illust
            a=await r.observe_author('1',reason='direct_follow',main_follow=True)
            assert a.related_discovery_state=='pending' and not a.include_illust
            assert await r.complete_discovery(a.id)
            a=await r.observe_author('1',reason='direct_follow',main_follow=True)
            assert a.related_discovery_state=='completed'
            b=await r.observe_author('2',reason='related_bookmark')
            assert not b.enabled and b.related_discovery_state=='not_requested'
            c=await r.observe_author('3',reason='direct_bookmark')
            assert c.enabled and c.include_illust and c.related_discovery_state=='not_requested'
            d=await r.observe_author('4',reason='direct_follow',main_follow=True)
            assert d.related_discovery_state=='pending'
            await r.archive.author('5',name='legacy')
            e=await r.observe_author('5',reason='direct_follow',main_follow=True)
            assert e.related_discovery_state=='legacy_unknown'
            assert [x.target_id for x in await r.pending_discovery()]==['4']
            with pytest.raises(ValueError): await r.observe_author('6',reason='direct_follow')
    finally: await engine.dispose()
