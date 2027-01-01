"""Disposable real-codec acceptance test (no database, Redis or archive access).

Run inside the intended deployment: python -m app.storage.v10_codec_selftest
"""
import json
from pathlib import Path
import random
import tempfile
import time

from PIL import Image, PngImagePlugin, ImageCms
from app.storage.transparent_storage import Asset, JxlCodec, TransparentStorage, digest
from app.storage.png_metadata import extract


def verify_codec(codec=None):
    codec=codec or JxlCodec()
    with tempfile.TemporaryDirectory(prefix='pixiv-v10-codec-test-') as temp:
        root=Path(temp)
        storage=TransparentStorage(root,codec)
        png=root/'1.png'
        im=Image.new('RGBA',(512,512),(31,94,173,127))
        info=PngImagePlugin.PngInfo()
        info.add_text('Software','V10 synthetic acceptance fixture')
        im.save(png,compress_level=0,pnginfo=info,dpi=(150,150),
                icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes())
        jpg=root/'2.jpg'
        im=Image.frombytes('RGB',(768,768),random.Random(2027).randbytes(768*768*3))
        im.save(jpg,quality=95,subsampling=0)
        output=[]
        for p in (png,jpg):
            start=time.monotonic()
            original=p.read_bytes()
            a=Asset(root,p.name,digest(original),len(original),'illust','image',1,3)
            if storage.compress(a)!='compressed' or not p.is_file():
                raise RuntimeError('Codec acceptance: compression did not publish verified candidate')
            if storage.audit(a)['state']!='verified_both':
                raise RuntimeError('Codec acceptance: pre-reclaim audit failed')
            def interrupt():raise RuntimeError('simulated interruption')
            try:
                storage.reclaim(a,before_unlink=interrupt)
            except RuntimeError as exc:
                if str(exc)!='simulated interruption':raise
            if not p.is_file():raise RuntimeError('Codec acceptance: interruption removed original')
            if storage.reclaim(a)!='reclaimed' or p.exists():
                raise RuntimeError('Codec acceptance: reclaim failed')
            result=storage.read(a)
            if (extract(original)!=extract(result) if p.suffix=='.png' else original!=result):
                raise RuntimeError('Codec acceptance: restored data mismatch')
            if storage.audit(a)['state']!='verified_compressed':
                raise RuntimeError('Codec acceptance: compressed-only audit failed')
            output.append(dict(format=p.suffix,original_bytes=len(original),
                compressed_bytes=(root/(p.name+'.jxl')).stat().st_size,seconds=round(time.monotonic()-start,3)))
        return output


if __name__=='__main__':
    print(json.dumps({'status':'PASS','samples':verify_codec()},ensure_ascii=False,indent=2))
