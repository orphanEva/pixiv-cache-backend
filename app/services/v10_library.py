"""V10 local-only read service. Access is checked on every media request,
including cache hits; no Pixiv calls, writes to the DB, or queued refreshes.
"""
from __future__ import annotations
import asyncio
from collections import OrderedDict
import mimetypes
from pathlib import Path
import time
from app.core.security import cache_read_allowed
from app.repositories.v10_library import LibraryRepository
from app.services.v10_library_stats import LibraryStatsService
from app.models.v10 import Author, WorkVersionFile
from sqlalchemy import select, func
from app.storage.v10_avatar import AvatarStorage
from app.queues.v10_archive_dispatch import positive_id
from app.storage.transparent_storage import Asset, TransparentStorage
from app.storage.v10_stream import RawMediaReader
from app.services.v10_media import MediaBusy, PreparedMedia, blocking


class MediaDenied(PermissionError): pass


class DecodedCache:
    def __init__(self,max_bytes=512*1024**2,ttl=300,concurrency=4,max_pending=16):
        if max_bytes<0 or ttl<=0 or concurrency<=0 or max_pending<=0:raise ValueError('Invalid decode limits')
        self.max_bytes=max_bytes;self.ttl=ttl;self.entries=OrderedDict();self.bytes=0
        self.slots=asyncio.Semaphore(concurrency)
        self.inflight={};self.max_pending=max_pending

    def _get(self,key):
        now=time.monotonic()
        for stale in [k for k,(expires,_) in self.entries.items() if expires<=now]:
            self.bytes-=len(self.entries.pop(stale)[1])
        entry=self.entries.pop(key,None)
        if entry is None:return None
        expires,data=entry
        if expires<=time.monotonic():self.bytes-=len(data);return None
        self.entries[key]=entry
        return data

    def _put(self,key,data):
        if len(data)>self.max_bytes:return
        old=self.entries.pop(key,None)
        if old:self.bytes-=len(old[1])
        while self.entries and self.bytes+len(data)>self.max_bytes:
            _,(_,evicted)=self.entries.popitem(last=False);self.bytes-=len(evicted)
        self.entries[key]=(time.monotonic()+self.ttl,data);self.bytes+=len(data)

    async def read(self,key,loader):
        existing=self._get(key)
        if existing is not None:return existing
        task=self.inflight.get(key)
        if task is None:
            if len(self.inflight)>=self.max_pending:raise MediaBusy("Decode queue is full")
            async def run():
                try:
                    async with self.slots:
                        data=await asyncio.to_thread(loader)
                        if len(data)>128*1024**2:raise ValueError("Decoded media exceeds limit")
                        self._put(key,data)
                        return data
                finally:
                    self.inflight.pop(key,None)
            task=asyncio.create_task(run()); self.inflight[key]=task
            # If every waiter disconnects, retrieve a potential exception.
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        return await asyncio.shield(task)


class LibraryService:
    def __init__(self,session_factory,storage:TransparentStorage,cache:DecodedCache):
        self.session_factory=session_factory;self.storage=storage;self.cache=cache
        self.statistics=LibraryStatsService(session_factory)
        self.raw_reader=RawMediaReader(storage)
        self.media_slots=asyncio.Semaphore(8)

    @staticmethod
    def _summary(work,name):
        return dict(id=work.id,pixiv_id=work.pixiv_id,kind=work.work_kind,type=work.type,title=work.title,caption=work.caption,author_id=work.author_id,author_name=name,status=work.status,accessible=cache_read_allowed(work.status),page_count=work.page_count,current_version=work.current_version_no,created_at=work.created_at,remote_created_at=work.remote_create_at)

    @staticmethod
    def _file(work,version,file):
        return dict(id=file.id,page_index=file.page_index,file_type=file.file_type,filename=Path(file.file_path).name,size_bytes=file.file_size,sha256=file.file_hash,download_url=f'/media/{work.work_kind}/{work.pixiv_id}/versions/{version.version_num}/{file.id}')

    async def works(self,**filters):
        async with self.session_factory() as s:
            repo=LibraryRepository(s)
            rows=await repo.works(**filters)
            covers=await repo.work_covers([vid for w,_,vid in rows if cache_read_allowed(w.status)])
            return [dict(self._summary(w,name),cover_url=self._media_url(w.work_kind,w.pixiv_id,w.current_version_no,covers.get(vid)) if cache_read_allowed(w.status) else None) for w,name,vid in rows]

    async def series(self,**filters):
        async with self.session_factory() as s:
            repo=LibraryRepository(s)
            rows=await repo.series(**filters)
            covers=await repo.series_covers([a.id for a,_ in rows])
            return [dict(id=a.id,pixiv_id=a.pixiv_id,type=a.type,title=a.title,caption=a.caption,author_id=a.author_id,author_name=name,published_total=a.published_total,is_completed=a.is_completed,cover_url=self._media_url(*covers[a.id]) if a.id in covers else None) for a,name in rows]

    async def series_detail(self,kind,pixiv_id,*,after_order=None,after_work_id=None,limit=100):
        async with self.session_factory() as s:
            result=await LibraryRepository(s).series_detail(kind,pixiv_id,after_order=after_order,after_work_id=after_work_id,limit=limit+1)
            if result is None:return None
            (series,name),chapters=result
            next_cursor=dict(after_order=chapters[limit-1][0].series_order,after_work_id=chapters[limit-1][0].pixiv_work_id) if len(chapters)>limit else None
            return dict(id=series.id,pixiv_id=series.pixiv_id,type=series.type,title=series.title,caption=series.caption,author_id=series.author_id,author_name=name,published_total=series.published_total,is_completed=series.is_completed,chapters=[dict(pixiv_id=m.pixiv_work_id,work_id=m.work_id,order=m.series_order,status=m.status,title=title,accessible=cache_read_allowed(status) if status else False,kind=kind) for m,title,status,kind in chapters[:limit]],next_cursor=next_cursor)

    @staticmethod
    def _media_url(kind,pixiv_id,version_no,file_id):
        return f'/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}' if file_id is not None else None

    @staticmethod
    def _author(a):
        return dict(id=a.id,name=a.name,account=a.account,description=a.description,avatar_url=f'/api/library/authors/{a.id}/avatar' if a.avatar_path else None,discovery_type=a.discovery_type,counts={k:getattr(a,f'local_{k}_count') for k in ('novel','illust','manga','ugoira','novel_series','manga_series')})

    async def authors(self,**filters):
        async with self.session_factory() as s:
            return [self._author(a) for a in await LibraryRepository(s).authors(**filters)]

    async def author(self,author_id):
        async with self.session_factory() as s:
            a=await LibraryRepository(s).author(author_id)
            return self._author(a) if a else None

    async def tags(self,**filters):
        async with self.session_factory() as s:
            return [dict(row) for row in await LibraryRepository(s).tags(**filters)]

    async def author_avatar(self, author_id):
        try:
            aid=positive_id(author_id)
        except ValueError as exc:
            raise FileNotFoundError('Author unavailable') from exc
        async with self.session_factory() as s:
            author=await s.get(Author,aid)
            if author is None or not author.avatar_path:
                raise FileNotFoundError('Avatar unavailable')
            path=author.avatar_path
        try:
            return await asyncio.to_thread(AvatarStorage(self.storage.root).read,aid,path)
        except (OSError,ValueError) as exc:
            raise FileNotFoundError('Avatar unavailable') from exc

    async def detail(self,kind,pixiv_id,*,version_no=None):
        async with self.session_factory() as s:
            repo=LibraryRepository(s); row=await repo.detail(kind,pixiv_id,version_no=version_no)
            if row is None:return None
            work,name,version=row
            result=self._summary(work,name)
            result.update(version=version.version_num,title=version.title,caption=version.caption,tags=version.tags_snapshot or [],files=[])
            if result['accessible']:
                result['files']=[self._file(work,version,f) for f in await repo.assets(version.id)]
            return result

    async def history(self,kind,pixiv_id,**filters):
        async with self.session_factory() as s:
            repo=LibraryRepository(s);row=await repo.detail(kind,pixiv_id)
            if row is None:return None
            if not cache_read_allowed(row[0].status):raise MediaDenied('Resource is not currently accessible')
            return [dict(version=v.version_num,title=v.title,caption=v.caption,archived_at=v.archived_at,version_token=v.version_token) for v in await repo.history(kind,pixiv_id,**filters)]

    @staticmethod
    def _registration_key(v,f):
        return (v.id,f.id,v.storage_path,f.file_path,f.file_hash,f.file_size,f.file_type,f.page_index)

    async def _resolve_media(self,kind,pixiv_id,version_no,file_id):
        async with self.session_factory() as s:
            row=await LibraryRepository(s).registered_media(kind,pixiv_id,version_no,file_id)
            if row is None:raise FileNotFoundError('No such registered media')
            w,v,f=row
            if not cache_read_allowed(w.status):raise MediaDenied('Resource is not currently accessible')
            path=Path(v.storage_path)
            historical_type=path.relative_to(self.storage.root).parts[0]
            image_count=0
            if f.file_type=='image' and f.page_index>0 and Path(f.file_path).suffix.lower() in ('.png','.jpg','.jpeg'):
                image_count=await s.scalar(select(func.count()).select_from(WorkVersionFile).where(
                    WorkVersionFile.version_id==v.id,WorkVersionFile.file_type=='image'))
            asset=Asset(path,f.file_path,f.file_hash,f.file_size,historical_type,f.file_type,f.page_index,image_count)
            key=self._registration_key(v,f)
            mime=mimetypes.guess_type(f.file_path)[0] or 'application/octet-stream'
            if mime not in ('image/jpeg','image/png','image/gif','image/webp','image/avif',
                            'video/mp4','video/webm','application/zip','application/json','text/plain'):
                mime='application/octet-stream'
        async def guard():
            async with self.session_factory() as s:
                row=await LibraryRepository(s).registered_media(kind,pixiv_id,version_no,file_id)
                if row is None or not cache_read_allowed(row[0].status) or self._registration_key(row[1],row[2])!=key:
                    raise MediaDenied('Resource access or registration changed')
        return asset,key,mime,guard

    async def open_media(self,kind,pixiv_id,version_no,file_id,*,buffered=False):
        if self.media_slots.locked():raise MediaBusy('Media concurrency limit reached')
        await self.media_slots.acquire()
        raw=None
        try:
            asset,key,mime,guard=await self._resolve_media(kind,pixiv_id,version_no,file_id)
            if buffered and asset.original_size>32*1024**2:
                raise ValueError('Use streaming media path')
            raw=await blocking(self.raw_reader.open,asset,cleanup=lambda handle:handle.close() if handle else None)
            data=None
            if raw is None:
                data=await self.cache.read(key,lambda:self.storage.read(asset))
            await guard()
            await blocking(self.storage._check_mount)
            return PreparedMedia(raw,data,mime,guard,self.storage._check_mount,self.media_slots.release)
        except BaseException:
            if raw is not None:raw.close()
            self.media_slots.release()
            raise

    async def media(self,kind,pixiv_id,version_no,file_id):
        prepared=await self.open_media(kind,pixiv_id,version_no,file_id,buffered=True)
        try:
            return b''.join([chunk async for chunk in prepared.chunks(0,prepared.size)]),prepared.mime
        finally:
            prepared.close()

    async def novel_body(self,pixiv_id,*,version_no=None):
        detail=await self.detail('novel',pixiv_id,version_no=version_no)
        if detail is None:raise FileNotFoundError('No such novel')
        if not detail['accessible']:raise MediaDenied('Novel is not currently accessible')
        body=next((f for f in detail['files'] if f['file_type']=='novel_txt'),None)
        if body is None:raise FileNotFoundError('Missing registered novel body')
        data,_=await self.media('novel',pixiv_id,detail['version'],body['id'])
        return data.decode('utf-8')
