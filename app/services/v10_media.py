"""Bounded media transfer; independent of the HTTP adapter."""
import asyncio
import time
import anyio

from app.storage.v10_stream import CHUNK_SIZE


class MediaBusy(OSError):
    pass


async def blocking(operation, *args, cleanup=None):
    """Do not close a descriptor while an offloaded read still owns it."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            with anyio.CancelScope(shield=True):
                result = await asyncio.shield(task)
                if cleanup is not None:
                    cleanup(result)
        except Exception:
            pass
        raise


class PreparedMedia:
    def __init__(self, raw, data, mime, guard, mount_check, release):
        self.raw = raw
        self.data = data
        self.size = raw.size if raw is not None else len(data)
        self.mime = mime
        self.guard = guard
        self.mount_check = mount_check
        self.release = release
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                if self.raw is not None:
                    self.raw.close()
                self.data = None
            finally:
                self.release()

    async def chunks(self, start, stop):
        last_check = time.monotonic()
        since_check = 0
        try:
            await self.guard()
            while start < stop:
                if since_check >= 4*1024**2 or time.monotonic()-last_check >= 2:
                    await self.guard()
                    last_check = time.monotonic()
                    since_check = 0
                await blocking(self.mount_check)
                length = min(CHUNK_SIZE, stop-start)
                if self.raw is not None:
                    data = await blocking(self.raw.read, start, length)
                else:
                    data = self.data[start:start+length]
                yield data
                start += length
                since_check += length
        finally:
            self.close()
