"""Small, validated avatar downloads. Store relative content-addressed paths."""
from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
from pathlib import Path
import re
from urllib.parse import urlsplit

from PIL import Image
from app.queues.v10_archive_dispatch import positive_id
from app.storage.transparent_storage import atomic_bytes

MAX_AVATAR_BYTES = 8 * 1024 * 1024
MAX_AVATAR_PIXELS = 4 * 1024 * 1024
FORMATS = {'PNG': ('png','image/png'), 'JPEG': ('jpg','image/jpeg'), 'WEBP': ('webp','image/webp')}


def safe_avatar_url(url):
    if not isinstance(url,str) or '\\' in url or any(ord(c)<32 for c in url):
        return False
    try:
        p = urlsplit(url)
        return p.scheme == 'https' and p.netloc.lower() in (
            'i.pximg.net','i.pximg.net:443','s.pximg.net','s.pximg.net:443') and bool(p.path) and not p.fragment
    except ValueError:
        return False


def inspect_image(data):
    if not 0 < len(data) <= MAX_AVATAR_BYTES:
        raise ValueError('Invalid avatar size')
    try:
        with Image.open(BytesIO(data)) as im:
            if im.format not in FORMATS or im.width * im.height > MAX_AVATAR_PIXELS or getattr(im,'n_frames',1)!=1:
                raise ValueError('Unsupported avatar image')
            result = FORMATS[im.format]
            im.load()
            return result
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError('Invalid avatar image') from exc


class AvatarStorage:
    def __init__(self, root: Path, http_client=None, *, mount_guard=None):
        self.root = root.resolve(strict=True)
        self.http_client = http_client
        self.mount_guard = mount_guard

    def _folder(self, author_id):
        folder = self.root / 'authors' / positive_id(author_id)
        if folder.resolve() != folder:
            raise ValueError('Unsafe avatar directory')
        return folder

    async def fetch(self, author_id, url):
        if not safe_avatar_url(url) or self.http_client is None:
            raise ValueError('Invalid avatar URL or client')
        data = bytearray()
        async with self.http_client.stream('GET',url,follow_redirects=False,
                                           headers={'Referer':'https://www.pixiv.net/'}) as response:
            response.raise_for_status()
            declared = response.headers.get('content-length')
            if declared and int(declared)>MAX_AVATAR_BYTES:
                raise ValueError('Avatar too large')
            async for chunk in response.aiter_bytes(64*1024):
                if len(data)+len(chunk)>MAX_AVATAR_BYTES:
                    raise ValueError('Avatar too large')
                data.extend(chunk)
        return await asyncio.to_thread(self.publish,author_id,bytes(data))

    def publish(self, author_id, data):
        if self.mount_guard:self.mount_guard.check()
        extension,_ = inspect_image(data)
        digest = hashlib.sha256(data).hexdigest()
        folder = self._folder(author_id)
        folder.mkdir(parents=True,exist_ok=True)
        path = folder / f'{digest}.{extension}'
        if path.resolve()!=path:
            raise ValueError('Unsafe avatar file')
        if not path.exists() or path.stat().st_size != len(data) or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
            atomic_bytes(path,data)
        return path.relative_to(self.root).as_posix()

    def read(self, author_id, relative_path):
        folder = self._folder(author_id)
        rel = Path(relative_path)
        path = self.root / rel
        if (rel.is_absolute() or path.parent != folder or path.resolve()!=path
                or not re.fullmatch(r'[0-9a-f]{64}\.(png|jpg|webp)',path.name)
                or not path.is_file() or not 0<path.stat().st_size<=MAX_AVATAR_BYTES):
            raise FileNotFoundError('Avatar unavailable')
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest()!=path.stem:
            raise FileNotFoundError('Avatar checksum mismatch')
        extension,content_type = inspect_image(data)
        if path.suffix != '.'+extension:
            raise FileNotFoundError('Avatar type mismatch')
        return data,content_type
