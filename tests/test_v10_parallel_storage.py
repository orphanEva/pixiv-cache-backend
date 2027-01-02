"""Deterministic concurrency tests: barriers prove overlap, not wall-clock guesses."""
from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import threading

import pytest

from app.storage.transparent_storage import MANIFEST, TransparentStorage
from test_v10_foundation import TestCodec, asset_for, make_png


class BarrierCodec(TestCodec):
    def __init__(self, participants, stage):
        super().__init__()
        self.barrier = threading.Barrier(participants, timeout=10)
        self.stage = stage
        self.lock = threading.Lock()
        self.remaining = participants

    def _meet(self, stage):
        with self.lock:
            wait = self.stage == stage and self.remaining > 0
            if wait:
                self.remaining -= 1
        if wait:
            self.barrier.wait()

    def encode(self, source, destination, **kwargs):
        self._meet('encode')
        super().encode(source, destination, **kwargs)

    def decode(self, source, destination):
        self._meet('decode')
        super().decode(source, destination)


def pages(root, count):
    assets = []
    for idx in range(1, count + 1):
        raw = root / f'{idx}.png'
        make_png(raw)
        assets.append(asset_for(raw, page_index=idx, page_count=count+1))
    return assets


def manifest(root):
    return json.loads((root / MANIFEST).read_text())['files']


def test_eight_same_version_encoders_overlap_and_keep_every_manifest_entry(tmp_path):
    assets = pages(tmp_path, 8)
    storage = TransparentStorage(tmp_path, BarrierCodec(8, 'encode'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(storage.compress, assets)) == ['compressed'] * 8
    assert set(manifest(tmp_path)) == {a.file_path for a in assets}
    assert all(storage.audit(a)['state'] == 'verified_both' for a in assets)


def test_eight_same_version_reclaim_decoders_overlap_and_preserve_entries(tmp_path):
    assets = pages(tmp_path, 8)
    initial = TransparentStorage(tmp_path, TestCodec())
    for asset in assets:
        assert initial.compress(asset) == 'compressed'
    old_manifest = manifest(tmp_path)
    storage = TransparentStorage(tmp_path, BarrierCodec(8, 'decode'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(storage.reclaim, assets)) == ['reclaimed'] * 8
    assert manifest(tmp_path) == old_manifest
    assert all(storage.audit(a)['state'] == 'verified_compressed' for a in assets)
    assert all(not (tmp_path / a.file_path).exists() for a in assets)


def test_duplicate_same_asset_only_one_commit_and_safe_reclaim(tmp_path):
    raw = tmp_path / '1.png'
    make_png(raw)
    asset = asset_for(raw, page_count=3)
    storage = TransparentStorage(tmp_path, BarrierCodec(2, 'encode'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda a: storage.compress(a, remove_original=True), [asset, asset]))
    assert sorted(results) == ['already_compressed', 'compressed']
    assert list(manifest(tmp_path)) == [asset.file_path]
    assert storage.audit(asset)['state'] == 'verified_compressed'


def test_raw_changes_during_encoding_never_publish_or_delete(tmp_path):
    raw = tmp_path / '1.png'
    make_png(raw)
    asset = asset_for(raw)
    replacement = b'replaced during encoding'

    class Mutator(TestCodec):
        def encode(self, source, destination, **kwargs):
            assert source != raw
            raw.write_bytes(replacement)
            super().encode(source, destination, **kwargs)

    storage = TransparentStorage(tmp_path, Mutator())
    with pytest.raises(ValueError, match='Original file changed'):
        storage.compress(asset, remove_original=True)
    assert raw.read_bytes() == replacement
    assert not (tmp_path / MANIFEST).exists()
    assert not (tmp_path / '1.png.jxl').exists()


def test_repair_during_reclaim_verification_keeps_repaired_original(tmp_path):
    raw = tmp_path / '1.png'
    make_png(raw)
    original = raw.read_bytes()
    asset = asset_for(raw)
    initial = TransparentStorage(tmp_path, TestCodec())
    initial.compress(asset)

    class RepairDuringDecode(TestCodec):
        def decode(self, source, destination):
            # Repair is a real version-lock writer; it must not deadlock with
            # a decoder that works outside that lock.
            done = threading.Event()
            errors = []
            def repair():
                try:
                    initial.install_verified_original(asset)
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    done.set()
            thread = threading.Thread(target=repair, daemon=True)
            thread.start()
            assert done.wait(5), 'repair blocked by decoder version lock'
            assert not errors
            super().decode(source, destination)

    storage = TransparentStorage(tmp_path, RepairDuringDecode())
    with pytest.raises(ValueError, match='Manifest entry changed'):
        storage.reclaim(asset)
    assert raw.read_bytes() == original
    assert initial.audit(asset)['state'] == 'verified_raw'


def test_payload_changes_during_outside_lock_verification_preserve_raw(tmp_path):
    raw = tmp_path / '1.png'
    make_png(raw)
    asset = asset_for(raw)
    initial = TransparentStorage(tmp_path, TestCodec())
    initial.compress(asset)

    class Mutator(TestCodec):
        def decode(self, source, destination):
            (tmp_path / '1.png.jxl').write_bytes(b'corrupted')
            super().decode(source, destination)

    storage = TransparentStorage(tmp_path, Mutator())
    with pytest.raises(ValueError, match='Compressed file changed|Missing/unsafe compressed asset|Invalid compressed file registration'):
        storage.reclaim(asset)
    assert raw.exists()


@pytest.mark.skipif(not all(shutil.which(x) for x in ('cjxl', 'djxl')), reason='real JPEG XL executables unavailable')
def test_real_codec_parallel_publish_and_reclaim(tmp_path):
    assets = pages(tmp_path, 4)
    storage = TransparentStorage(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(storage.compress, assets)) == ['compressed'] * 4
        assert list(pool.map(storage.reclaim, assets)) == ['reclaimed'] * 4
    assert all(storage.audit(a)['state'] == 'verified_compressed' for a in assets)
