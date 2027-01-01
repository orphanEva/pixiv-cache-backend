"""Bind archive work to the intended mounted filesystem, not a fallback directory."""
from dataclasses import dataclass
from pathlib import Path
import os
import stat

from app.core.errors import ArchiveStorageError


@dataclass(frozen=True)
class ArchiveMount:
    root: Path
    mount_point: Path
    device: int
    root_inode: int
    volume_id: str | None = None

    @classmethod
    def verify(cls, root: Path, mount_point: Path, volume_id=None):
        root=root.resolve(strict=True)
        mount=mount_point.resolve(strict=True)
        if (not root.is_dir() or not root.is_relative_to(mount)
                or not os.path.ismount(mount) or root.stat().st_dev!=mount.stat().st_dev):
            raise ArchiveStorageError('Archive root is not on the expected mounted filesystem')
        st=root.stat()
        result=cls(root,mount,st.st_dev,st.st_ino,volume_id)
        result.check()
        return result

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
            if self.volume_id is not None:
                marker=self.root/'.pixiv-v10-volume'
                # Do not follow symlinks or read arbitrary large files.
                fd=os.open(marker,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
                try:
                    st=os.fstat(fd)
                    if (not stat.S_ISREG(st.st_mode) or st.st_dev!=self.device
                            or st.st_size>256 or os.read(fd,257).decode('ascii').strip()!=self.volume_id):
                        raise ArchiveStorageError('Archive volume marker mismatch')
                finally:os.close(fd)
        except (OSError, UnicodeError) as exc:
            raise ArchiveStorageError('Archive mount unavailable') from exc
