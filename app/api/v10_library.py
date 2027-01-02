"""V10 local library router factory. Not mounted in the legacy V9 app."""
from typing import Literal
from subprocess import SubprocessError
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, Request
from app.core.security import authorized
from app.core.errors import ArchiveStorageError
from app.services.v10_library import LibraryService, MediaDenied
from app.services.v10_media import MediaBusy
from app.api.v10_media import media_response

Kind = Literal['novel','illust','manga','ugoira']
Namespace = Literal['novel','illust']
Status = Literal['active','deleted','private','unavailable','auth_required','error']


def page(items, limit, key='id'):
    return {'items':items[:limit],'next_cursor':items[limit-1][key] if len(items)>limit else None}


def make_library_router(service: LibraryService, api_key: str):
    async def auth(x_api_key: str | None = Header(default=None)):
        if len(api_key)<32:raise HTTPException(503,'API key not configured')
        if not authorized(api_key,x_api_key):raise HTTPException(401,'Invalid API key')
    router=APIRouter(dependencies=[Depends(auth)],tags=['v10-library'])

    @router.get('/api/library/works')
    async def works(kind: Kind, before_id: int | None=Query(None,gt=0),limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255),author_id:str|None=None,tag:str|None=Query(None,max_length=128),tag_id:int|None=Query(None,gt=0),status:Status|None=None):
        items=await service.works(kind=kind,before_id=before_id,limit=limit+1,search=q,author_id=author_id,tag=tag,tag_id=tag_id,status=status,standalone=True)
        return page(items,limit)

    @router.get('/api/library/series')
    async def series(kind:Literal['novel','manga'],before_id:int|None=Query(None,gt=0),limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255),author_id:str|None=None):
        items=await service.series(kind=kind,before_id=before_id,limit=limit+1,search=q,author_id=author_id)
        return page(items,limit)

    @router.get('/api/library/series/{kind}/{pixiv_id}')
    async def series_detail(kind:Literal['novel','manga'],pixiv_id:str,after_order:int|None=Query(None,ge=0),after_work_id:str|None=Query(None,pattern=r'^[0-9]{1,32}$'),limit:int=Query(100,ge=1,le=200)):
        if after_order is not None and after_work_id is None:raise HTTPException(422,'Chapter cursor requires after_work_id')
        result=await service.series_detail(kind,pixiv_id,after_order=after_order,after_work_id=after_work_id,limit=limit)
        if result is None:raise HTTPException(404,'Series not found')
        return result

    @router.get('/api/library/authors')
    async def authors(before_id:str|None=None,limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255)):
        items=await service.authors(before_id=before_id,limit=limit+1,search=q)
        return page(items,limit)

    @router.get('/api/library/authors/{author_id}')
    async def author(author_id:str):
        result=await service.author(author_id)
        if result is None:raise HTTPException(404,'Author not found')
        return result

    @router.get('/api/library/tags')
    async def tags(after_id:int|None=Query(None,ge=0),limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=128)):
        return page(await service.tags(after_id=after_id,limit=limit+1,search=q),limit)

    def stats_snapshot(kind):
        result=service.statistics.read(kind)
        if result is None:
            raise HTTPException(503,'Library statistics are being prepared',headers={'Retry-After':'5'})
        return result

    @router.get('/api/library/stats')
    async def stats():
        return stats_snapshot('overview')

    @router.get('/api/library/stats/storage')
    async def storage_stats():
        return stats_snapshot('storage')

    @router.get('/api/library/authors/{author_id}/avatar')
    async def avatar(author_id:str):
        try:
            data,content_type=await service.author_avatar(author_id)
        except FileNotFoundError as exc:
            raise HTTPException(404,'Avatar not available') from exc
        return Response(data,media_type=content_type,headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff'})

    @router.get('/api/library/works/{kind}/{pixiv_id}')
    async def detail(kind: Namespace,pixiv_id:str,version:int|None=Query(None,ge=1)):
        result=await service.detail(kind,pixiv_id,version_no=version)
        if result is None:raise HTTPException(404,'Archived work not found')
        return result

    @router.get('/api/library/works/{kind}/{pixiv_id}/history')
    async def history(kind: Namespace,pixiv_id:str,before_version:int|None=Query(None,ge=1),limit:int=Query(30,ge=1,le=200)):
        try: result=await service.history(kind,pixiv_id,before_version=before_version,limit=limit+1)
        except MediaDenied as exc: raise HTTPException(403,str(exc)) from exc
        if result is None:raise HTTPException(404,'Archived work not found')
        return page(result,limit,'version')

    @router.get('/api/library/novels/{pixiv_id}/body')
    async def body(pixiv_id:str,version:int|None=Query(None,ge=1)):
        try: content=await service.novel_body(pixiv_id,version_no=version)
        except MediaDenied as exc:raise HTTPException(403,str(exc)) from exc
        except FileNotFoundError as exc:raise HTTPException(404,'Novel body not found') from exc
        except (OSError,ValueError,SubprocessError,ArchiveStorageError) as exc:raise HTTPException(503,'Novel body cannot be read') from exc
        return Response(content,media_type='text/plain',headers={'Cache-Control':'private, no-store'})

    @router.get('/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}')
    @router.head('/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}')
    async def media(request:Request,kind:Namespace,pixiv_id:str,version_no:int,file_id:int):
        try: prepared=await service.open_media(kind,pixiv_id,version_no,file_id)
        except MediaBusy as exc:raise HTTPException(503,str(exc),headers={'Retry-After':'2'}) from exc
        except MediaDenied as exc:raise HTTPException(403,str(exc)) from exc
        except FileNotFoundError as exc:raise HTTPException(404,'Media not found') from exc
        except (OSError,ValueError,SubprocessError,ArchiveStorageError) as exc:raise HTTPException(503,'Media cannot be read') from exc
        return media_response(prepared,request)
    return router
