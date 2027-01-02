"""V10 storage writer fence tests; no production Redis or files."""
import asyncio
from types import SimpleNamespace

import pytest

from app.core.errors import ArchiveMaintenanceError
from app.storage.v10_writer_guard import bind_writer, get_current_writer, require_writer_alive


class Lease:
    def __init__(self):
        self.lost = False
        self.owned = True
        self.lock = SimpleNamespace(owned=self.is_owned)
    def ensure_alive(self):
        if self.lost:
            raise RuntimeError('lost')
    async def is_owned(self):
        return self.owned


@pytest.mark.asyncio
async def test_writer_checks_work_and_queue_and_propagates_to_thread():
    lease = Lease()
    claims = []
    async def claim():
        claims.append(1)
        if len(claims)>1:
            raise RuntimeError('claim lost')
    with bind_writer(lease,claim) as fence:
        assert await asyncio.to_thread(get_current_writer) is fence
        await require_writer_alive()
        with pytest.raises(ArchiveMaintenanceError):
            await require_writer_alive()
        with pytest.raises(ArchiveMaintenanceError):
            await asyncio.to_thread(fence.check_alive)
    assert get_current_writer() is None


@pytest.mark.asyncio
async def test_context_exit_invalidates_retained_writer_and_no_overlap():
    gate=asyncio.Event()
    lease=Lease()
    async def child():
        await gate.wait()
        with pytest.raises(ArchiveMaintenanceError):
            await require_writer_alive()
    with bind_writer(lease):
        with pytest.raises(ArchiveMaintenanceError,match='Nested'):
            with bind_writer(Lease()):
                pass
        task=asyncio.create_task(child())
    gate.set()
    await task


@pytest.mark.asyncio
async def test_actual_work_ownership_is_checked_not_only_heartbeat():
    lease=Lease()
    with bind_writer(lease):
        await require_writer_alive()
        lease.owned=False
        with pytest.raises(ArchiveMaintenanceError):
            await require_writer_alive()
