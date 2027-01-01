"""Explicit current-version repair; no fresh-version fallback or hash rewriting."""
import asyncio
from pathlib import Path
import re
import tempfile
import shutil
from app.storage.transparent_storage import fingerprint
from app.core.errors import ArchiveStorageError

VERIFIED=('verified_raw','verified_both','verified_compressed')


class RepairService:
    def __init__(self,storage,materializer):
        self.storage,self.materializer=storage,materializer

    async def inspect(self,assets):
        if not assets:
            raise ArchiveStorageError('No registered files to repair')
        damaged=[]
        for asset in assets:
            report=await asyncio.to_thread(self.storage.audit,asset)
            if report['state'] not in VERIFIED:
                # A size-only legacy raw file cannot be proven intact. Do not
                # overwrite it or report a successfully verified repair.
                if not asset.original_hash or not re.fullmatch('[0-9a-fA-F]{64}',asset.original_hash):
                    raise ArchiveStorageError('Repair requires original SHA256')
                if asset.file_type not in ('image','novel_txt'):
                    raise ArchiveStorageError('Unsupported damaged registered asset')
                # Refuse corrupt entire manifest, symlinks and missing directory.
                self.storage._paths(asset)
                local=await asyncio.to_thread(self.storage.exact_raw,asset)
                damaged.append((asset,local))
        return damaged

    async def apply(self,snapshot,damaged,guard):
        loop=asyncio.get_running_loop()
        def before_publish():
            asyncio.run_coroutine_threadsafe(guard(),loop).result(timeout=60)
        for asset,local in damaged:
            await guard()
            # The directory is existing and checked, and only the damaged
            # original is downloaded into an isolated same-filesystem candidate.
            folder=None
            try:
                candidate=None
                if not local:
                    self.storage._paths(asset)
                    folder=Path(tempfile.mkdtemp(prefix='.repair-',dir=asset.version_dir))
                    identity=fingerprint(folder.stat())[:2]
                    candidate=folder/'candidate'
                    await self.materializer.fetch_repair_candidate(snapshot,asset,candidate)
                task=asyncio.create_task(asyncio.to_thread(self.storage.install_verified_original,
                    asset,candidate,before_publish=before_publish))
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await task
                    raise
            except ValueError as exc:
                raise ArchiveStorageError('Registered original could not be restored exactly') from exc
            finally:
                if folder is not None:
                    # Never recursively clean a replacement mount after loss.
                    self.storage._check_mount()
                    if folder.resolve()==folder and fingerprint(folder.stat())[:2]==identity:
                        shutil.rmtree(folder)
            if not await asyncio.to_thread(self.storage.verify,asset):
                raise ArchiveStorageError('Repaired file verification failed')
