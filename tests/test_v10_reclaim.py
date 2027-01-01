"""Fault injection and integrity cases. The codec stub is NOT libjxl."""
import hashlib
import json
import shutil
import pytest
from PIL import Image, PngImagePlugin
from app.storage.transparent_storage import TransparentStorage, entry_digest, MANIFEST
from app.storage.v10_codec_selftest import verify_codec
from test_v10_foundation import TestCodec, make_png, asset_for


def test_reclaim_interruption_and_fsync_failure(tmp_path,monkeypatch):
    raw=tmp_path/'1.png'
    make_png(raw)
    asset=asset_for(raw)
    storage=TransparentStorage(tmp_path,TestCodec())
    assert storage.compress(asset)=='compressed'
    def cancel():raise RuntimeError('guard denied')
    with pytest.raises(RuntimeError,match='guard denied'):
        storage.reclaim(asset,before_unlink=cancel)
    assert raw.exists() and storage.verify(asset)
    from app.storage import transparent_storage as mod
    with monkeypatch.context() as m:
        def bad_sync(path):raise OSError('fsync failed')
        m.setattr(mod,'sync_file',bad_sync)
        with pytest.raises(OSError):storage.reclaim(asset)
    assert raw.exists() and storage.audit(asset)['state']=='verified_both'
    assert storage.reclaim(asset)=='reclaimed'
    assert not raw.exists() and storage.audit(asset)['state']=='verified_compressed'
    assert storage.reclaim(asset)=='already_reclaimed'


def test_metadata_tamper_even_if_resealed(tmp_path):
    raw=tmp_path/'1.png'; make_png(raw,metadata=False)
    asset=asset_for(raw); storage=TransparentStorage(tmp_path,TestCodec())
    assert storage.compress(asset)=='compressed'
    altered=tmp_path/'altered.png'
    info=PngImagePlugin.PngInfo();info.add_text('Software','altered')
    with Image.open(raw) as im:im.save(altered,pnginfo=info)
    from app.storage.png_metadata import extract
    path=tmp_path/MANIFEST
    manifest=json.loads(path.read_text())
    entry=manifest['files']['1.png']
    entry['png']=extract(altered.read_bytes())
    entry['entry_hash']=entry_digest(entry)
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError,match='metadata/pixels'):
        storage.reclaim(asset)
    assert raw.exists()
    assert storage.audit(asset)['state']=='invalid'


def test_changed_payload_during_lease_check(tmp_path):
    raw=tmp_path/'1.png';make_png(raw)
    asset=asset_for(raw);storage=TransparentStorage(tmp_path,TestCodec())
    storage.compress(asset)
    def change():
        (tmp_path/'1.png.jxl').write_bytes(b'corruption')
    with pytest.raises(ValueError,match='changed before reclaim'):
        storage.reclaim(asset,before_unlink=change)
    assert raw.exists() and storage.audit(asset)['state']=='invalid'


def test_seal_and_legacy_manifest_upgrade(tmp_path):
    raw=tmp_path/'1.png';make_png(raw)
    asset=asset_for(raw);storage=TransparentStorage(tmp_path,TestCodec())
    storage.compress(asset)
    manifest_path=tmp_path/MANIFEST
    m=json.loads(manifest_path.read_text());entry=m['files']['1.png']
    del entry['entry_hash'];manifest_path.write_text(json.dumps(m))
    assert storage.pending_assets([asset])=={asset}
    assert storage.audit(asset)['sealed'] is False
    assert storage.reclaim(asset)=='reclaimed'
    assert storage.audit(asset)['sealed']
    m=json.loads(manifest_path.read_text());m['files']['1.png']['png']['mode']='RGB'
    manifest_path.write_text(json.dumps(m))
    assert storage.audit(asset)['state']=='invalid'
    with pytest.raises(ValueError,match='checksum'):
        storage.read(asset)


def test_backfill_skips_known_results(tmp_path):
    raw=tmp_path/'1.png';make_png(raw)
    asset=asset_for(raw);storage=TransparentStorage(tmp_path,TestCodec())
    assert storage.pending_assets([asset])=={asset}
    storage.compress(asset)
    assert not storage.pending_assets([asset])
    assert storage.pending_assets([asset],reclaim=True)=={asset}
    storage.reclaim(asset)
    assert not storage.pending_assets([asset],reclaim=True)
    palette=tmp_path/'2.png';Image.new('P',(128,128)).save(palette)
    a=asset_for(palette)
    assert storage.compress(a)=='unsupported_png'
    assert palette.exists() and not storage.pending_assets([a],reclaim=True)


@pytest.mark.skipif(not all(shutil.which(x) for x in ('cjxl','djxl')),reason='real JPEG XL executables unavailable')
def test_actual_jxl_codec():
    assert len(verify_codec())==2
