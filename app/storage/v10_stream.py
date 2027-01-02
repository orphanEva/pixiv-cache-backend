"""Pinned raw-file handles; hash verification uses bounded sequential reads."""
from collections import OrderedDict
import hashlib
import os
import stat
import threading
import time

from app.storage.transparent_storage import fingerprint

CHUNK_SIZE = 256 * 1024


class RawHandle:
    def __init__(self, fd, st):
        self.fd = fd
        self.initial = st
        self.size = st.st_size

    def read(self, offset, length):
        if self.fd is None:
            raise ValueError('Closed media handle')
        before = os.fstat(self.fd)
        self._check(before)
        data = os.pread(self.fd, length, offset)
        self._check(os.fstat(self.fd))
        if len(data) != length:
            raise IOError('Media truncated during read')
        return data

    def _check(self, st):
        # Unlink by the compressor changes ctime but leaves the pinned
        # immutable inode readable. Other changes invalidate this stream.
        old = self.initial
        if (fingerprint(st)[:4] != fingerprint(old)[:4] or
                (st.st_ctime_ns != old.st_ctime_ns and st.st_nlink != 0)):
            raise IOError('Media changed during read')

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)


class RawMediaReader:
    def __init__(self, storage, *, max_verified=4096, ttl=300):
        self.storage = storage
        self.max_verified = max_verified
        self.ttl = ttl
        self.verified = OrderedDict()
        self.lock = threading.Lock()

    def _verify(self, fd, st, expected):
        if not expected:
            return
        key = (*fingerprint(st), expected.lower())
        with self.lock:
            expires = self.verified.pop(key, 0)
            if expires > time.monotonic():
                self.verified[key] = expires
                return
        h = hashlib.sha256()
        for offset in range(0, st.st_size, CHUNK_SIZE):
            data = os.pread(fd, min(CHUNK_SIZE, st.st_size-offset), offset)
            if not data:
                raise IOError('Media truncated during verification')
            h.update(data)
        if h.hexdigest() != expected.lower() or fingerprint(os.fstat(fd)) != fingerprint(st):
            raise ValueError('Original file does not match registered hash/size')
        with self.lock:
            self.verified[key] = time.monotonic() + self.ttl
            while len(self.verified) > self.max_verified:
                self.verified.popitem(last=False)

    def open(self, asset):
        version, raw = self.storage._paths(asset)
        with self.storage._locked(version, shared=True):
            entry = self.storage._manifest(version)['files'].get(asset.file_path)
            try:
                fd = os.open(raw, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if entry is not None and asset.eligible:
                    return None
                raise
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size != asset.original_size:
                    raise ValueError('Raw file size/type does not match registration')
                if entry is not None and not asset.original_hash:
                    raise ValueError('Missing original hash')
                self._verify(fd, st, asset.original_hash)
                return RawHandle(fd, st)
            except BaseException:
                os.close(fd)
                raise
