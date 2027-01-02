"""V10 transparent per-version image storage; no database writes or remote calls.

Callers must pass a registered version directory/file path and enforce access.
Linux flock coordinates short version snapshots and manifest commits; codec
work uses private snapshots outside the exclusive lock. No automatic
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
import stat
import re
import io
from PIL import Image
import tempfile
from typing import Protocol

from app.storage import png_metadata

MANIFEST = 'storage_manifest.json'
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
SKIP_POLICY = 1


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry_digest(entry):
    payload={k:v for k,v in entry.items() if k!='entry_hash'}
    return digest(json.dumps(payload,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())


def fingerprint(st):
    return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns


def sync_file(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('Unsafe storage file')
        os.fsync(fd)
        return fingerprint(st)
    finally:os.close(fd)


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
    def __init__(self, root: Path, codec: Codec | None = None, *, mount_guard=None):
        self.root = root.resolve(strict=True)
        self.codec = codec or JxlCodec()
        self.mount_guard=mount_guard

    def _check_mount(self):
        if self.mount_guard:self.mount_guard.check()

    def _paths(self, asset: Asset):
        self._check_mount()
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
            return {'format_version': 1, 'files': {}, 'skips': {}}
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError('Manifest too large')
        data = json.loads(path.read_bytes())
        if data.get('format_version') != 1 or not isinstance(data.get('files'), dict):
            raise ValueError('Invalid manifest')
        if 'skips' in data and not isinstance(data['skips'],dict):raise ValueError('Invalid manifest skips')
        return data

    def _write_manifest(self,version,manifest):
        self._check_mount()
        data=json.dumps(manifest,ensure_ascii=False,sort_keys=True).encode()
        if len(data)>MAX_MANIFEST_BYTES:raise ValueError('Manifest exceeds limit')
        atomic_bytes(version / MANIFEST,data)

    @staticmethod
    def _check_original(asset, raw_data):
        if len(raw_data) != asset.original_size or not asset.original_hash or digest(raw_data) != asset.original_hash.lower():
            raise ValueError('Original file does not match registered hash/size')

    def _entry_shape(self,asset,version,entry):
        if not isinstance(entry,dict) or not asset.eligible:
            raise ValueError('Invalid compressed registration')
        seal=entry.get('entry_hash')
        if seal is not None and seal!=entry_digest(entry):
            raise ValueError('Manifest entry checksum mismatch')
        expected_codec='jxl_png' if Path(asset.file_path).suffix.lower()=='.png' else 'jxl_jpeg'
        if entry.get('codec')!=expected_codec:
            raise ValueError('Unexpected codec for logical path')
        if entry['original_hash'] != asset.original_hash.lower() or entry['original_size'] != asset.original_size:
            raise ValueError('Manifest does not match DB registration')
        expected = asset.file_path + '.jxl'
        if entry['stored_path'] != expected:
            raise ValueError('Unexpected physical asset path')
        stored = version / expected
        if stored.resolve() != stored or not stored.is_file() or not 0 < stored.stat().st_size <= MAX_IMAGE_BYTES:
            raise ValueError('Missing/unsafe compressed asset')
        if (type(entry.get('stored_size')) is not int or stored.stat().st_size != entry['stored_size']
                or not isinstance(entry.get('stored_hash'),str) or not re.fullmatch('[0-9a-f]{64}',entry['stored_hash'])
                or (expected_codec=='jxl_png' and not isinstance(entry.get('png'),dict))):
            raise ValueError('Invalid compressed file registration')
        return stored

    def _decode_entry(self, asset, source, entry):
        with tempfile.TemporaryDirectory(prefix='pixiv-jxl-read-') as scratch:
            destination = Path(scratch) / ('decoded' + Path(asset.file_path).suffix.lower())
            self.codec.decode(source, destination)
            if destination.stat().st_size > MAX_IMAGE_BYTES * 4:
                raise ValueError('Decoded file exceeds read limit')
            decoded = destination.read_bytes()
        if entry['codec'] == 'jxl_jpeg':
            self._check_original(asset, decoded)
            return decoded
        if entry['codec'] == 'jxl_png':
            return png_metadata.restore(decoded, entry['png'])
        raise ValueError('Unknown storage codec')

    def _entry_read(self,asset,version,entry):
        stored=self._entry_shape(asset,version,entry)
        if digest(stored.read_bytes())!=entry['stored_hash']:
            raise ValueError('Compressed file checksum mismatch')
        return self._decode_entry(asset,stored,entry)

    def read(self, asset: Asset) -> bytes:
        version, raw = self._paths(asset)
        # A version that has never used compression needs no lock file for a
        # read if caller is using only uncompressed V9; V10 always coordinates.
        with self._locked(version, shared=True):
            entry = self._manifest(version)['files'].get(asset.file_path)
            if entry is None:
                if not raw.is_file() or raw.stat().st_size != asset.original_size:
                    raise ValueError("Raw file size does not match DB registration")
                data=raw.read_bytes()
                if asset.original_hash:self._check_original(asset,data)
                return data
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
                    self._entry_shape(asset,version,entry)
                return True
        except Exception:
            return False

    def audit(self,asset: Asset):
        """Full local hash/round-trip audit, never grants access or removes files."""
        result={'state':'invalid','raw_bytes':0,'compressed_bytes':0}
        try:
            version,raw=self._paths(asset)
            with self._locked(version,shared=True):
                entry=self._manifest(version)['files'].get(asset.file_path)
                present=raw.is_file()
                result['raw_bytes']=raw.stat().st_size if present else 0
                if present:
                    if raw.stat().st_size!=asset.original_size:
                        raise ValueError('Original size mismatch')
                    if asset.original_hash:
                        with raw.open('rb') as fp:
                            if hashlib.file_digest(fp,'sha256').hexdigest()!=asset.original_hash.lower():
                                raise ValueError('Raw checksum mismatch')
                if entry is not None:
                    stored=self._entry_shape(asset,version,entry)
                    result['compressed_bytes']=stored.stat().st_size
                    self._entry_read(asset,version,entry)
                    if present and entry['codec']=='jxl_png' and png_metadata.extract(raw.read_bytes())!=entry['png']:
                        raise ValueError('PNG manifest differs from original metadata')
                    result['state']='verified_both' if present else 'verified_compressed'
                    result['sealed']=bool(entry.get('entry_hash'))
                elif present:
                    result['state']='verified_raw' if asset.original_hash else 'hash_missing'
                else:
                    result['state']='missing'
        except Exception as exc:
            result['error_type']=type(exc).__name__
        return result

    def verify(self, asset: Asset) -> bool:
        return self.audit(asset)['state'] in ('verified_both','verified_compressed','verified_raw')

    @staticmethod
    def _exact_file(path,asset):
        if not asset.original_hash or not re.fullmatch(r'[0-9a-fA-F]{64}',asset.original_hash):
            return False
        try:
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd,'rb') as handle:
                st=os.fstat(handle.fileno())
                return (stat.S_ISREG(st.st_mode) and st.st_size==asset.original_size
                        and hashlib.file_digest(handle,'sha256').hexdigest()==asset.original_hash.lower())
        except OSError:
            return False

    def exact_raw(self,asset):
        version,raw=self._paths(asset)
        with self._locked(version,shared=True):
            # A wholly malformed manifest cannot be safely reconstructed from
            # one file: other entries may be the only copy of their asset.
            self._manifest(version)
            return self._exact_file(raw,asset)

    def install_verified_original(self,asset,candidate=None,*,before_publish=None):
        """Restore the registered original bytes, never change DB identity.
        Only a valid existing manifest may be edited. A bad per-file compressed
        entry is retired AFTER the exact raw file is durable. Its payload is
        not deleted; a later compressor may replace that orphan safely.
        """
        version,raw=self._paths(asset)
        with self._locked(version):
            manifest=self._manifest(version)
            if not self._exact_file(raw,asset):
                if (candidate is None or candidate.resolve(strict=True)!=candidate
                        or not candidate.is_relative_to(version) or candidate==raw
                        or not self._exact_file(candidate,asset)):
                    raise ValueError('Repair candidate differs from original registration')
                verified_fp=sync_file(candidate)
                if not self._exact_file(candidate,asset):raise ValueError("Repair candidate changed")
                # Pin directory and check mount/registration/lease immediately
                # before atomically replacing only the broken registered path.
                parent_fd=os.open(raw.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                source_fd=None
                try:
                    source_fd=os.open(candidate.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                    candidate_fp=fingerprint(os.stat(candidate.name,dir_fd=source_fd,follow_symlinks=False))
                    if candidate_fp!=verified_fp:raise ValueError("Repair candidate changed")
                    if before_publish:before_publish()
                    self._check_mount()
                    if (fingerprint(os.stat(candidate.name,dir_fd=source_fd,follow_symlinks=False))!=candidate_fp
                            or fingerprint(os.fstat(parent_fd))[:2]!=fingerprint(raw.parent.stat())[:2]):
                        raise ValueError('Repair destination or candidate changed')
                    if raw.is_symlink() or (raw.exists() and not raw.is_file()):
                        raise ValueError('Unsafe repair destination')
                    os.replace(candidate.name,raw.name,src_dir_fd=source_fd,dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                finally:
                    if source_fd is not None:os.close(source_fd)
                    os.close(parent_fd)
            if not self._exact_file(raw,asset):
                raise ValueError('Repaired raw file failed verification')
            sync_file(raw)
            sync_dir(raw.parent)
            if asset.file_path in manifest['files'] or asset.file_path in manifest.get('skips',{}):
                if before_publish:before_publish()
                self._check_mount()
                manifest['files'].pop(asset.file_path,None)
                manifest.get('skips',{}).pop(asset.file_path,None)
                self._write_manifest(version,manifest)
            return 'repaired'

    def has_committed(self,asset):
        """Structural check only; reclaim still fully verifies before unlink."""
        try:
            version,_=self._paths(asset)
            with self._locked(version,shared=True):
                entry=self._manifest(version)['files'].get(asset.file_path)
                self._entry_shape(asset,version,entry)
                return True
        except Exception:return False

    def pending_assets(self,assets,*,reclaim=False,min_saving=0.05):
        """Cheap, per-version manifest/presence scan. Full hashes belong to audit."""
        groups={}
        for asset in assets:
            if asset.eligible:groups.setdefault(asset.version_dir,[]).append(asset)
        pending=set()
        for items in groups.values():
            try:
                version,_=self._paths(items[0])
                with self._locked(version,shared=True):
                    manifest=self._manifest(version)
                    for asset in items:
                        try:
                            _,raw=self._paths(asset)
                            entry=manifest['files'].get(asset.file_path)
                            if entry:
                                self._entry_shape(asset,version,entry)
                                if (raw.is_file() and raw.stat().st_size==asset.original_size
                                        and not reclaim and entry.get('entry_hash')) or not raw.exists():
                                    continue
                            elif raw.is_file() and raw.stat().st_size==asset.original_size:
                                skip=manifest.get('skips',{}).get(asset.file_path)
                                if isinstance(skip,dict) and skip.get('reason') in ('unsupported_png','unsupported_image','insufficient_saving') and skip==self._skip_record(asset,skip['reason'],min_saving):
                                    continue
                            pending.add(asset)
                        except Exception:
                            pending.add(asset)
            except Exception:
                pending.update(items)
        return pending

    @staticmethod
    def _skip_record(asset,reason,min_saving):
        return dict(policy=SKIP_POLICY,reason=reason,original_hash=asset.original_hash,
                    original_size=asset.original_size,min_saving=min_saving)

    def _record_skip(self,asset,version,manifest,reason,min_saving):
        manifest.setdefault('skips',{})[asset.file_path]=self._skip_record(asset,reason,min_saving)
        self._write_manifest(version,manifest)
        return reason

    @staticmethod
    def _snapshot_bytes(path, size):
        """Snapshot a bounded regular file, fingerprinting the very bytes read."""
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size != size or not 0 < size <= MAX_IMAGE_BYTES:
                raise ValueError('Unsafe snapshot file')
            data = handle.read(size + 1)
            fp = fingerprint(st)
            if len(data) != size or fingerprint(os.fstat(handle.fileno())) != fp:
                raise ValueError('File changed during snapshot')
        return data, fp

    @staticmethod
    def _path_fp(path):
        return fingerprint(path.stat(follow_symlinks=False))

    def _check_version(self, asset, version, raw, identity):
        if self._paths(asset) != (version, raw) or self._path_fp(version)[:2] != identity:
            raise ValueError('Version directory changed during codec operation')

    def _verify_committed(self, asset, *, reclaim=False, before_unlink=None):
        """Verify a private copy of the persisted payload without the version lock.

        On commit compare the selected entry and both file identities against
        the snapshot. Unrelated manifest entries may change concurrently.
        The latest committed manifest is sealed/fsynced under the short write
        lock; only then may the service's registration/lease guard permit unlink.
        """
        version, raw = self._paths(asset)
        with self._locked(version, shared=True):
            identity = self._path_fp(version)[:2]
            manifest = self._manifest(version)
            entry = manifest['files'].get(asset.file_path)
            if entry is None:
                return 'not_compressed'
            stored = self._entry_shape(asset, version, entry)
            compressed, stored_fp = self._snapshot_bytes(stored, entry['stored_size'])
            try:
                original, raw_fp = self._snapshot_bytes(raw, asset.original_size)
            except FileNotFoundError:
                original, raw_fp = None, None

        if digest(compressed) != entry['stored_hash']:
            raise ValueError('Compressed file checksum mismatch')
        if original is not None:
            self._check_original(asset, original)
            if entry['codec'] == 'jxl_png' and png_metadata.extract(original) != entry['png']:
                raise ValueError('Persisted PNG metadata/pixels differ from original')
        # The decoder sees exactly the bytes captured from the committed
        # payload, even if a concurrent repair replaces its physical path.
        with tempfile.TemporaryDirectory(prefix='pixiv-jxl-verify-') as scratch:
            source = Path(scratch) / 'snapshot.jxl'
            source.write_bytes(compressed)
            self._decode_entry(asset, source, entry)

        with self._locked(version):
            self._check_version(asset, version, raw, identity)
            manifest = self._manifest(version)
            if manifest['files'].get(asset.file_path) != entry:
                raise ValueError('Manifest entry changed during verification')
            if self._entry_shape(asset, version, entry) != stored or self._path_fp(stored) != stored_fp:
                raise ValueError('Compressed file changed during verification')
            # Another worker may have safely reclaimed the same file already.
            try:
                current_raw_fp = self._path_fp(raw)
            except FileNotFoundError:
                return 'already_reclaimed' if reclaim else 'already_compressed'
            if raw_fp is None or current_raw_fp != raw_fp:
                raise ValueError('Original file changed during verification')
            if not entry.get('entry_hash'):
                entry['entry_hash'] = entry_digest(entry)
                manifest['files'][asset.file_path] = entry
                self._write_manifest(version, manifest)
            if not reclaim:
                return 'already_compressed'

            # Keep the last durability and deletion checks in the exclusive
            # section. A pinned directory prevents unlinking a replacement
            # path if the mount or parent directory changes.
            parent_fd = os.open(raw.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            raw_fd = None
            try:
                raw_fd = os.open(raw.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
                if fingerprint(os.fstat(raw_fd)) != raw_fp:
                    raise ValueError('Original file changed before reclaim')
                committed = self._manifest(version)['files'].get(asset.file_path)
                if committed != entry:
                    raise ValueError('Manifest changed before reclaim')
                if sync_file(stored) != stored_fp:
                    raise ValueError('Compressed file changed before reclaim')
                manifest_fp = sync_file(version / MANIFEST)
                sync_dir(stored.parent)
                if stored.parent != version:
                    sync_dir(version)
                if self._manifest(version)['files'].get(asset.file_path) != committed:
                    raise ValueError('Manifest changed after fsync')
                if before_unlink:
                    before_unlink()
                self._check_version(asset, version, raw, identity)
                if (fingerprint(os.stat(raw.name, dir_fd=parent_fd, follow_symlinks=False)) != raw_fp
                        or self._path_fp(stored) != stored_fp
                        or self._path_fp(version / MANIFEST) != manifest_fp
                        or fingerprint(os.fstat(parent_fd))[:2] != self._path_fp(raw.parent)[:2]):
                    raise ValueError('Storage changed before reclaim')
                os.unlink(raw.name, dir_fd=parent_fd)
                os.fsync(parent_fd)
                return 'reclaimed'
            finally:
                if raw_fd is not None:
                    os.close(raw_fd)
                os.close(parent_fd)

    def reclaim(self, asset: Asset, *, before_unlink=None):
        if not asset.eligible:
            return 'ineligible'
        return self._verify_committed(asset, reclaim=True, before_unlink=before_unlink)

    def _prepare_candidate(self, asset, original, min_saving):
        """Encode and validate from immutable private input, never live raw paths."""
        suffix = Path(asset.file_path).suffix.lower()
        png = suffix == '.png'
        try:
            if png:
                metadata = png_metadata.extract(original)
            else:
                with Image.open(io.BytesIO(original)) as im:
                    if im.format != 'JPEG' or not 0 < im.width * im.height <= png_metadata.MAX_PIXELS or getattr(im, 'n_frames', 1) != 1:
                        raise ValueError('Unsupported JPEG')
                metadata = None
        except (ValueError, OSError, Image.DecompressionBombError):
            return ('unsupported_png' if png else 'unsupported_image'), None, None

        with tempfile.TemporaryDirectory(prefix='.jxl-', dir=asset.version_dir) as scratch:
            source = Path(scratch) / ('source' + suffix)
            source.write_bytes(original)
            candidate = Path(scratch) / 'candidate.jxl'
            restored = Path(scratch) / ('restored' + suffix)
            self.codec.encode(source, candidate, png=png, effort=7 if png else 3)
            if not 0 < candidate.stat().st_size <= MAX_IMAGE_BYTES:
                return 'insufficient_saving', None, None
            compressed = candidate.read_bytes()
            self.codec.decode(candidate, restored)
            if restored.stat().st_size > MAX_IMAGE_BYTES * 4:
                return 'unsupported_image', None, None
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
            entry['entry_hash'] = entry_digest(entry)
            overhead = len(json.dumps({asset.file_path: entry}, ensure_ascii=False).encode())
            if len(compressed) + overhead > asset.original_size * (1-min_saving):
                return 'insufficient_saving', None, None
            return 'compressed', entry, compressed

    def _existing_result(self, asset, remove_original):
        result = self._verify_committed(asset, reclaim=remove_original)
        if result == 'not_compressed':
            # A concurrent repair retired the entry. Retry from the queue.
            raise ValueError('Manifest entry changed before verification')
        return 'already_compressed'

    def compress(self, asset: Asset, *, remove_original=False, min_saving=0.05) -> str:
        if not asset.eligible:
            return 'ineligible'
        if not 0 <= min_saving < 1:
            raise ValueError('Invalid minimum saving')
        version, raw = self._paths(asset)
        # Snapshot under a shared lock (other pages can read concurrently).
        with self._locked(version, shared=True):
            identity = self._path_fp(version)[:2]
            manifest = self._manifest(version)
            existing = manifest['files'].get(asset.file_path) is not None
            if not existing:
                original, raw_fp = self._snapshot_bytes(raw, asset.original_size)
                skip = manifest.get('skips', {}).get(asset.file_path)
        if existing:
            return self._existing_result(asset, remove_original)

        self._check_original(asset, original)
        if isinstance(skip, dict) and skip.get('reason') in ('unsupported_png', 'unsupported_image', 'insufficient_saving') and skip == self._skip_record(asset, skip['reason'], min_saving):
            return skip['reason']
        result, entry, compressed = self._prepare_candidate(asset, original, min_saving)

        # Reload the *latest* manifest under the exclusive lock. Never overwrite
        # other pages' concurrent commits nor a winner for this same page.
        with self._locked(version):
            self._check_version(asset, version, raw, identity)
            manifest = self._manifest(version)
            existing = manifest['files'].get(asset.file_path) is not None
            if not existing:
                if self._path_fp(raw) != raw_fp:
                    raise ValueError('Original file changed during compression')
                if entry is None:
                    return self._record_skip(asset, version, manifest, result, min_saving)
                stored = raw.with_name(raw.name + '.jxl')
                if stored.is_symlink():
                    raise ValueError('Unsafe compressed path')
                atomic_bytes(stored, compressed)
                # Verify persisted bytes equal the already round-trip-verified
                # candidate before publishing the manifest. No codec under lock.
                persisted, stored_fp = self._snapshot_bytes(stored, entry['stored_size'])
                if digest(persisted) != entry['stored_hash']:
                    raise ValueError('Persisted candidate checksum mismatch')
                if self._path_fp(raw) != raw_fp or self._path_fp(stored) != stored_fp:
                    raise ValueError('Storage changed before manifest publication')
                manifest['files'][asset.file_path] = entry
                manifest.get('skips', {}).pop(asset.file_path, None)
                self._write_manifest(version, manifest)
                if self._manifest(version)['files'].get(asset.file_path) != entry:
                    raise ValueError('Committed manifest differs from candidate')
        if existing:
            return self._existing_result(asset, remove_original)
        if remove_original:
            if self.reclaim(asset) == 'not_compressed':
                raise ValueError('Manifest entry changed before reclaim')
        return 'compressed'
