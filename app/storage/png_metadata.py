"""Preserve exact PNG ancillary chunks for supported non-interlaced 8-bit PNGs.

The JPEG XL representation is pixel-lossless, not a PNG bitstream archive.
Unknown unsafe chunks, palette/low/high bit-depth and animations stay raw.
"""
from __future__ import annotations
import base64
import hashlib
import io
import struct
import zlib
from PIL import Image

SIGNATURE = b'\x89PNG\r\n\x1a\n'
MAX_METADATA = 2 * 1024 * 1024
MAX_PIXELS = 20_000_000
# Known chunks remain meaningful because the original IHDR and native samples
# are preserved. Unknown safe-to-copy ancillary chunks are also retained.
KNOWN = {b'PLTE', b'tRNS', b'cHRM', b'gAMA', b'iCCP', b'sBIT', b'sRGB',
         b'bKGD', b'hIST', b'pHYs', b'sPLT', b'tIME', b'tEXt', b'zTXt',
         b'iTXt', b'eXIf', b'cICP', b'mDCv', b'cLLi', b'oFFs', b'sCAL', b'pCAL'}


def chunks(data: bytes):
    if not data.startswith(SIGNATURE):
        raise ValueError('Not PNG')
    offset = 8
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from('>I4s', data, offset)
        end = offset + 12 + length
        if end > len(data):
            raise ValueError('Truncated PNG chunk')
        payload = data[offset+8:end-4]
        crc, = struct.unpack_from('>I', data, end-4)
        if zlib.crc32(kind + payload) != crc:
            raise ValueError('PNG chunk CRC mismatch')
        yield kind, payload, data[offset:end]
        offset = end
        if kind == b'IEND':
            if offset != len(data):
                raise ValueError('Trailing PNG data')
            return
    raise ValueError('Missing PNG end')


def extract(data: bytes) -> dict:
    items = list(chunks(data))
    if not items or items[0][0] != b'IHDR' or len(items[0][1]) != 13:
        raise ValueError('Invalid PNG IHDR')
    w, h, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', items[0][1])
    if not 0 < w*h <= MAX_PIXELS or depth != 8 or color not in (0, 2, 4, 6) or compression or filtering or interlace:
        raise ValueError('Unsupported PNG layout; retain original')
    before, after = [], []
    seen_data = ended_data = False
    for kind, _, raw in items[1:]:
        if kind == b'IDAT':
            if ended_data:
                raise ValueError('Non-contiguous IDAT')
            seen_data = True
            continue
        if kind == b'IEND':
            break
        if kind in (b'acTL', b'fcTL', b'fdAT') or (kind not in KNOWN and not (kind[0] & 32 and kind[3] & 32)):
            raise ValueError(f'Unsupported PNG chunk: {kind!r}')
        if seen_data:
            ended_data = True
        (after if seen_data else before).append(raw)
    if not seen_data or sum(map(len, before+after)) > MAX_METADATA:
        raise ValueError('Missing image data or excessive PNG metadata')
    with Image.open(io.BytesIO(data)) as image:
        if image.format != 'PNG' or image.n_frames != 1:
            raise ValueError('Not static PNG')
        image.load()
        mode = {0:'L', 2:'RGB', 4:'LA', 6:'RGBA'}[color]
        if image.mode != mode:
            raise ValueError('Unexpected PNG mode')
    encode = lambda value: base64.b64encode(value).decode('ascii')
    return {'ihdr': encode(items[0][2]), 'before': [encode(x) for x in before],
            'after': [encode(x) for x in after], 'mode': mode,
            'size': [w,h], 'pixel_hash': pixel_hash(data, mode)}


def pixel_hash(data: bytes, mode: str) -> str:
    with Image.open(io.BytesIO(data)) as im:
        if im.n_frames != 1 or not 0 < im.width*im.height <= MAX_PIXELS:
            raise ValueError('Unsupported image dimensions or frames')
        # Canonical native samples and displayed RGBA, including transparency.
        native = im.convert(mode).tobytes()
        rgba = im.convert('RGBA').tobytes()
        h = hashlib.sha256(struct.pack('>II', *im.size) + mode.encode('ascii') + b'\0')
        h.update(native)
        h.update(rgba)
        return h.hexdigest()


def restore(decoded: bytes, meta: dict) -> bytes:
    mode = meta['mode']
    with Image.open(io.BytesIO(decoded)) as im:
        if im.n_frames != 1 or list(im.size) != meta['size'] or not 0 < im.width*im.height <= MAX_PIXELS:
            raise ValueError('Decoded PNG geometry mismatch')
        # A clean image avoids copying JXL-generated ICC or transparency chunks.
        clean = Image.frombytes(mode, im.size, im.convert(mode).tobytes())
        tmp = io.BytesIO()
        clean.save(tmp, format='PNG', compress_level=3)
    parts = list(chunks(tmp.getvalue()))
    decode = lambda value: base64.b64decode(value, validate=True)
    header = decode(meta['ihdr'])
    if parts[0][2] != header:
        raise ValueError('Restored PNG layout mismatch')
    # Replace only IDAT. Keep original color, DPI, text, and other chunks byte-exact.
    result = (SIGNATURE + header + b''.join(map(decode, meta['before'])) +
              b''.join(raw for kind, _, raw in parts if kind == b'IDAT') +
              b''.join(map(decode, meta['after'])) + parts[-1][2])
    if pixel_hash(result, mode) != meta['pixel_hash']:
        raise ValueError('Restored PNG samples or alpha differ')
    # Also require decoder RGBA to match restored RGBA; otherwise reject a
    # decoder/sidecar combination that changed transparency interpretation.
    if pixel_hash(decoded, mode) != meta['pixel_hash'] and not any(
        raw[4:8] == b'tRNS' for raw in map(decode, meta['before'])):
        raise ValueError('Decoded PNG pixels differ')
    return result
