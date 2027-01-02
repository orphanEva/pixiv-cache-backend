"""Task-local V10 filesystem writer fencing.

Async publication checks confirm both work lock and optional queue claim.
Threaded filesystem operations see the same context and can detect a known
lost lease without performing asyncio/Redis I/O from the worker thread.
"""
from contextlib import contextmanager
from contextvars import ContextVar

from app.core.errors import ArchiveMaintenanceError

_current = ContextVar('v10_archive_writer', default=None)


class WriterFence:
    def __init__(self, lease, claim_guard=None):
        self.lease = lease
        self.claim_guard = claim_guard
        self.lost = False

    def check_alive(self):
        try:
            if self.lost:
                raise ArchiveMaintenanceError('V10 archive writer lease lost')
            self.lease.ensure_alive()
        except Exception as exc:
            self.lost = True
            raise ArchiveMaintenanceError('V10 archive writer lease lost') from exc

    async def verify(self):
        self.check_alive()
        try:
            if self.claim_guard is not None:
                await self.claim_guard()
            if not await self.lease.lock.owned():
                raise ArchiveMaintenanceError('V10 archive work lock no longer owned')
            self.check_alive()
        except Exception as exc:
            self.lost = True
            raise ArchiveMaintenanceError('V10 archive writer lease lost') from exc


@contextmanager
def bind_writer(lease, claim_guard=None):
    if _current.get() is not None:
        raise ArchiveMaintenanceError('Nested V10 archive writer is not allowed')
    fence = WriterFence(lease, claim_guard)
    token = _current.set(fence)
    try:
        yield fence
    finally:
        fence.lost = True
        _current.reset(token)


def get_current_writer():
    return _current.get()


async def require_writer_alive():
    writer = get_current_writer()
    if writer is not None:
        await writer.verify()
