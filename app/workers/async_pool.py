"""Bounded async consumers; existing supervisor owns process restart."""
import asyncio
import logging

from sqlalchemy import select
from app.models.work import AccountMigrationState

logger = logging.getLogger(__name__)


def slot_consumer(base, slot):
    return f"{base}-c{slot}" if slot else base


def slot_heartbeat(base, slot):
    return f"{base}:c:{slot}" if slot else base


async def active_account_matches(settings, client, session):
    if not settings.account_migration_enabled:
        return True
    identity = str(await client.get_authenticated_user_id())
    active = (await session.execute(select(AccountMigrationState.active_user_id)
              .where(AccountMigrationState.id == 1))).scalar_one_or_none()
    return active is not None and str(active) == identity


async def run_consumer_pool(workers):
    tasks = [asyncio.create_task(w.run(), name=w.consumer) for w in workers]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for worker in workers:
            worker.stop()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
    finally:
        for worker in workers:
            worker.stop()
        await asyncio.gather(*tasks, return_exceptions=True)
        for worker in workers:
            try:
                worker.client.api.requests.close()
            except Exception:
                logger.warning("consumer_client_close_failed", extra={"consumer": worker.consumer})
