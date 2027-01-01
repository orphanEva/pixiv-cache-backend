"""Bind archive work to the intended mounted filesystem, not a fallback directory."""
from dataclasses import dataclass
from pathlib import Path
import os

from app.core.errors import ArchiveStorageError


@dataclass(frozen=True)
class ArchiveMount:
    root: Path
    mount_point: Path
    device: int
    root_inode: int

    @classmethod
    def verify(cls, root: Path, mount_point: Path):
        root=root.resolve(strict=True)
        mount=mount_point.resolve(strict=True)
        if (not root.is_dir() or not root.is_relative_to(mount)
                or not os.path.ismount(mount) or root.stat().st_dev!=mount.stat().st_dev):
            raise ArchiveStorageError('Archive root is not on the expected mounted filesystem')
        st=root.stat()
        return cls(root,mount,st.st_dev,st.st_ino)

    def check(self):
        try:
            if (self.root.resolve(strict=True)!=self.root or not self.root.is_dir()
                    or self.mount_point.resolve(strict=True)!=self.mount_point
                    or not os.path.ismount(self.mount_point)
                    or self.mount_point.stat().st_dev!=self.device):
                raise ArchiveStorageError('Archive mount unavailable')
            st=self.root.stat()
            if (st.st_dev,st.st_ino)!=(self.device,self.root_inode):
                raise ArchiveStorageError('Archive filesystem identity changed')
        except OSError as exc:
            raise ArchiveStorageError('Archive mount unavailable') from exc
