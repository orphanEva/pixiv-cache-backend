"""Single byte-range HTTP adapter for registered media."""
import re
from fastapi import Response
from starlette.responses import StreamingResponse


def byte_range(value, size):
    """Return a half-open interval, rejecting malformed/multiple ranges."""
    match = re.fullmatch(r'bytes=([0-9]{0,19})-([0-9]{0,19})', value.strip(), re.I)
    if not match or size <= 0:
        raise ValueError('Invalid byte range')
    first, last = match.groups()
    if not first:
        if not last or int(last) == 0:
            raise ValueError('Invalid suffix')
        return max(0, size-int(last)), size
    start = int(first)
    stop = min(size, int(last)+1) if last else size
    if start >= stop:
        raise ValueError('Unsatisfiable range')
    return start, stop


class MediaResponse(StreamingResponse):
    def __init__(self, prepared, start, stop, **kwargs):
        self.prepared = prepared
        super().__init__(prepared.chunks(start, stop), **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also covers disconnect before the body iterator begins.
            self.prepared.close()


def media_response(prepared, request):
    headers = {'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
               'Accept-Ranges':'bytes'}
    try:
        start, stop = 0, prepared.size
        status = 200
        # Range applies to GET only. No public validators are emitted, so
        # If-Range cannot match and requests a full representation.
        value = request.headers.get('range')
        if request.method == 'GET' and value is not None and 'if-range' not in request.headers:
            try:
                start, stop = byte_range(value, prepared.size)
            except ValueError:
                prepared.close()
                return Response(status_code=416,headers=dict(headers,**{'Content-Range':f'bytes */{prepared.size}'}))
            status = 206
            headers['Content-Range'] = f'bytes {start}-{stop-1}/{prepared.size}'
        headers['Content-Length'] = str(stop-start)
        if request.method == 'HEAD':
            prepared.close()
            return Response(status_code=200,media_type=prepared.mime,headers=headers)
        return MediaResponse(prepared,start,stop,status_code=status,media_type=prepared.mime,headers=headers)
    except BaseException:
        prepared.close()
        raise
