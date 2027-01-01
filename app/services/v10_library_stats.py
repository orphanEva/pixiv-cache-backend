"""On-demand background statistics with bounded refresh frequency.
A cold request never waits for SQL. Stale data survives transient DB failure.
No persistent cache, disk walks, or changes to the schema.
"""
import asyncio
from datetime import datetime, timezone
import logging
import time
from app.repositories.v10_library_stats import LibraryStatsRepository

logger = logging.getLogger(__name__)


class LibraryStatsService:
    def __init__(self, sessions, *, ttl=300, storage_ttl=1800, retry_delay=30, query_timeout=120):
        self.sessions = sessions
        self.ttls = dict(overview=ttl, storage=storage_ttl)
        self.retry_delay, self.query_timeout = retry_delay, query_timeout
        self.snapshots, self.last_success, self.next_attempt, self.tasks = {}, {}, {}, {}
        self.sql_slot = asyncio.Lock()
        self.closed = False

    def read(self, kind):
        if kind not in ('overview', 'storage'):
            raise ValueError('Unknown statistics kind')
        clock = time.monotonic()
        stale = clock - self.last_success.get(kind, float('-inf')) >= self.ttls[kind]
        if stale and not self.closed and kind not in self.tasks and clock >= self.next_attempt.get(kind, 0):
            self.tasks[kind] = asyncio.create_task(self._refresh(kind))
        snapshot = self.snapshots.get(kind)
        return dict(snapshot, stale=stale) if snapshot else None

    async def _refresh(self, kind):
        try:
            async with self.sql_slot:
                async with asyncio.timeout(self.query_timeout):
                    async with self.sessions() as session:
                        data = await getattr(LibraryStatsRepository(session), kind)()
                self.snapshots[kind] = dict(data, measured_at=datetime.now(timezone.utc).isoformat())
                self.last_success[kind] = time.monotonic()
        except Exception:
            logger.warning('V10 library statistics refresh failed (%s)', kind, exc_info=True)
            self.next_attempt[kind] = time.monotonic() + self.retry_delay
        finally:
            self.tasks.pop(kind, None)

    async def close(self):
        self.closed = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
