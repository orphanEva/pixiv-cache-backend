"""V10 transparent per-version image storage; no database writes or remote calls.

Callers must pass a registered version directory/file path and enforce access.
Linux flock coordinates readers and compressors of a version. No automatic
compression is wired into V9. Original deletion requires explicit opt-in.
"""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Protocol

from app.storage import png_metadata

MANIFEST = 'storage_manifest.json'
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sync_dir(path: Path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_bytes(path: Path, data: bytes):
    fd, name = tempfile.mkstemp(prefix='.publish-', dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


class Codec(Protocol):
    def encode(self, source: Path, destination: Path, *, png: bool, effort: int): ...
    def decode(self, source: Path, destination: Path): ...


@dataclass(frozen=True)
class JxlCodec:
    threads: int = 2
    timeout: int = 600

    def _run(self, args):
        subprocess.run(args, check=True, timeout=self.timeout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def encode(self, source, destination, *, png, effort):
        self._run(['cjxl', str(source), str(destination), f'--num_threads={self.threads}',
                   f'--effort={effort}', '--distance=0' if png else '--lossless_jpeg=1'])

    def decode(self, source, destination):
        self._run(['djxl', str(source), str(destination), f'--num_threads={self.threads}'])


@dataclass(frozen=True)
class Asset:
    version_dir: Path
    file_path: str
    original_hash: str | None
    original_size: int
    work_type: str
    file_type: str
    page_index: int
    page_count: int

    @property
    def eligible(self):
        return (self.work_type in ('illust','manga') and self.file_type == 'image' and
                self.page_count > 2 and self.page_index > 0 and
                Path(self.file_path).suffix.lower() in ('.jpg','.jpeg','.png') and
                0 < self.original_size <= MAX_IMAGE_BYTES and bool(self.original_hash))


class TransparentStorage:
    def __init__(self, root: Path, codec: Codec | None = None):
        self.root = root.resolve(strict=True)
        self.codec = codec or JxlCodec()

    def _paths(self, asset: Asset):
        version = asset.version_dir
        if not version.is_absolute() or version.resolve(strict=True) != version or not version.is_relative_to(self.root):
            raise ValueError('Unsafe version directory')
        if not version.is_dir():
            raise ValueError('Missing version directory')
        rel = Path(asset.file_path)
        if rel.is_absolute() or '..' in rel.parts or not rel.parts or any(p.startswith('.') for p in rel.parts):
            raise ValueError('Unsafe logical asset path')
        raw = version / rel
        if raw.resolve() != raw or not raw.is_relative_to(version):
            raise ValueError('Unsafe asset path')
        return version, raw

    @contextmanager
    def _locked(self, version, shared=False):
        fd = os.open(version / '.storage.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _manifest(self, version):
        path = version / MANIFEST
        if path.is_symlink():
            raise ValueError('Unsafe manifest')
        if not path.exists():
            return {'format_version': 1, 'files': {}}
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError('Manifest too large')
        data = json.loads(path.read_bytes())
        if data.get('format_version') != 1 or not isinstance(data.get('files'), dict):
            raise ValueError('Invalid manifest')
        return data

    @staticmethod
    def _check_original(asset, raw_data):
        if len(raw_data) != asset.original_size or not asset.original_hash or digest(raw_data) != asset.original_hash.lower():
            raise ValueError('Original file does not match registered hash/size')

    def _entry_read(self, asset, version, entry):
        if entry['original_hash'] != asset.original_hash.lower() or entry['original_size'] != asset.original_size:
            raise ValueError('Manifest does not match DB registration')
        expected = asset.file_path + '.jxl'
        if entry['stored_path'] != expected:
            raise ValueError('Unexpected physical asset path')
        stored = version / expected
        if stored.resolve() != stored or not stored.is_file() or not 0 < stored.stat().st_size <= MAX_IMAGE_BYTES:
            raise ValueError('Missing/unsafe compressed asset')
        if stored.stat().st_size != entry['stored_size'] or digest(stored.read_bytes()) != entry['stored_hash']:
            raise ValueError('Compressed file checksum mismatch')
        with tempfile.TemporaryDirectory(prefix='pixiv-jxl-read-') as scratch:
            destination = Path(scratch) / ('decoded' + Path(asset.file_path).suffix.lower())
            self.codec.decode(stored, destination)
            if destination.stat().st_size > MAX_IMAGE_BYTES * 4:
                raise ValueError('Decoded file exceeds read limit')
            decoded = destination.read_bytes()
        if entry['codec'] == 'jxl_jpeg':
            self._check_original(asset, decoded)
            return decoded
        if entry['codec'] == 'jxl_png':
            return png_metadata.restore(decoded, entry['png'])
        raise ValueError('Unknown storage codec')

    def read(self, asset: Asset) -> bytes:
        version, raw = self._paths(asset)
        # A version that has never used compression needs no lock file for a
        # read if caller is using only uncompressed V9; V10 always coordinates.
        with self._locked(version, shared=True):
            entry = self._manifest(version)['files'].get(asset.file_path)
            if entry is None:
                if not raw.is_file() or raw.stat().st_size != asset.original_size:
                    raise ValueError("Raw file size does not match DB registration")
                return raw.read_bytes()
            if raw.exists():
                data = raw.read_bytes()
                self._check_original(asset, data)
                return data
            return self._entry_read(asset, version, entry)

    def available(self, assets: list[Asset]) -> bool:
        """Cheap registration/presence check, NOT a checksum or pixel audit.

        A legacy raw file may have no hash. Compressed-only storage must have
        a matching manifest. Read one manifest under one version lock.
        """
        if not assets:
            return False
        try:
            version, _ = self._paths(assets[0])
            with self._locked(version, shared=True):
                entries = self._manifest(version)['files']
                for asset in assets:
                    directory, raw = self._paths(asset)
                    if directory != version:
                        return False
                    if raw.is_file() and raw.stat().st_size == asset.original_size:
                        continue
                    entry = entries.get(asset.file_path)
                    if not entry or not asset.original_hash:
                        return False
                    expected = asset.file_path + '.jxl'
                    stored = version / expected
                    codec = 'jxl_png' if raw.suffix.lower() == '.png' else 'jxl_jpeg'
                    if (not asset.eligible or entry['codec'] != codec
                            or entry['original_hash'] != asset.original_hash.lower()
                            or entry['original_size'] != asset.original_size
                            or entry['stored_path'] != expected
                            or stored.resolve() != stored or not stored.is_file()
                            or not 0 < stored.stat().st_size == entry['stored_size'] <= MAX_IMAGE_BYTES
                            or not isinstance(entry.get('stored_hash'), str)
                            or len(entry['stored_hash']) != 64
                            or (codec == 'jxl_png' and not isinstance(entry.get('png'), dict))):
                        return False
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def verify(self, asset: Asset) -> bool:
        version, raw = self._paths(asset)
        try:
            with self._locked(version, shared=True):
                entry = self._manifest(version)['files'].get(asset.file_path)
                if entry is not None:
                    self._entry_read(asset, version, entry)
                if raw.exists():
                    self._check_original(asset, raw.read_bytes())
                elif entry is None:
                    return False
                return True
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return False

    def compress(self, asset: Asset, *, remove_original=False, min_saving=0.05) -> str:
        if not asset.eligible:
            return 'ineligible'
        if not 0 <= min_saving < 1:
            raise ValueError('Invalid minimum saving')
        version, raw = self._paths(asset)
        with self._locked(version):
            manifest = self._manifest(version)
            previous = manifest['files'].get(asset.file_path)
            if previous is not None:
                self._entry_read(asset, version, previous)
                if raw.exists():
                    self._check_original(asset, raw.read_bytes())
                    if remove_original:
                        raw.unlink()
                        sync_dir(raw.parent)
                return 'already_compressed'
            if not raw.is_file():
                raise ValueError('Registered original missing')
            original = raw.read_bytes()
            self._check_original(asset, original)
            png = raw.suffix.lower() == '.png'
            try:
                metadata = png_metadata.extract(original) if png else None
            except ValueError:
                return 'unsupported_png'
            stored = raw.with_name(raw.name + '.jxl')
            if stored.is_symlink():
                raise ValueError('Unsafe compressed path')
            # An unregistered candidate could be left by a crash before the
            # manifest commit. It may be replaced ONLY after validating raw.
            with tempfile.TemporaryDirectory(prefix='.jxl-', dir=version) as scratch:
                candidate = Path(scratch) / 'candidate.jxl'
                restored = Path(scratch) / ('restored' + raw.suffix.lower())
                self.codec.encode(raw, candidate, png=png, effort=7 if png else 3)
                if not 0 < candidate.stat().st_size <= MAX_IMAGE_BYTES:
                    return 'insufficient_saving'
                compressed = candidate.read_bytes()
                self.codec.decode(candidate, restored)
                if restored.stat().st_size > MAX_IMAGE_BYTES * 4:
                    return 'unsupported_image'
                decoded = restored.read_bytes()
                if png:
                    png_metadata.restore(decoded, metadata)
                else:
                    self._check_original(asset, decoded)
                entry = {'stored_path': asset.file_path + '.jxl',
                         'codec': 'jxl_png' if png else 'jxl_jpeg',
                         'stored_hash': digest(compressed), 'stored_size': len(compressed),
                         'original_hash': asset.original_hash.lower(), 'original_size': asset.original_size}
                if metadata is not None:
                    entry['png'] = metadata
                overhead = len(json.dumps({asset.file_path: entry}, ensure_ascii=False).encode())
                if len(compressed) + overhead > asset.original_size*(1-min_saving):
                    return 'insufficient_saving'
                # Flush payload, then publish manifest, then optionally delete raw.
                # All three occur under the version lock; interrupted publish is
                # recoverable from the still-present original or committed entry.
                atomic_bytes(stored, compressed)
                manifest['files'][asset.file_path] = entry
                data = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
                if len(data) > MAX_MANIFEST_BYTES:
                    raise ValueError('Manifest exceeds limit')
                atomic_bytes(version / MANIFEST, data)
                self._entry_read(asset, version, entry)
                if remove_original:
                    raw.unlink()
                    sync_dir(raw.parent)
            return 'compressed'
