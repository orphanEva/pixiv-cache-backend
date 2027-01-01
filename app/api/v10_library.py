"""V10 local library router factory. Not mounted in the legacy V9 app."""
from typing import Literal
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from app.core.security import authorized
from app.services.v10_library import LibraryService, MediaDenied

Kind = Literal['novel','illust','manga','ugoira']
Namespace = Literal['novel','illust']


def make_library_router(service: LibraryService, api_key: str):
    async def auth(x_api_key: str | None = Header(default=None)):
        if len(api_key)<32:raise HTTPException(503,'API key not configured')
        if not authorized(api_key,x_api_key):raise HTTPException(401,'Invalid API key')
    router=APIRouter(dependencies=[Depends(auth)],tags=['v10-library'])

    @router.get('/api/library/works')
    async def works(kind: Kind, before_id: int | None=Query(None,gt=0),limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255),author_id:str|None=None,tag:str|None=Query(None,max_length=128)):
        items=await service.works(kind=kind,before_id=before_id,limit=limit,search=q,author_id=author_id,tag=tag,standalone=True)
        return {'items':items,'next_cursor':items[-1]['id'] if len(items)==limit else None}

    @router.get('/api/library/series')
    async def series(kind:Literal['novel','manga'],before_id:int|None=Query(None,gt=0),limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255),author_id:str|None=None):
        items=await service.series(kind=kind,before_id=before_id,limit=limit,search=q,author_id=author_id)
        return {'items':items,'next_cursor':items[-1]['id'] if len(items)==limit else None}

    @router.get('/api/library/series/{kind}/{pixiv_id}')
    async def series_detail(kind:Literal['novel','manga'],pixiv_id:str):
        result=await service.series_detail(kind,pixiv_id)
        if result is None:raise HTTPException(404,'Series not found')
        return result

    @router.get('/api/library/authors')
    async def authors(before_id:str|None=None,limit:int=Query(30,ge=1,le=200),q:str|None=Query(None,max_length=255)):
        items=await service.authors(before_id=before_id,limit=limit,search=q)
        return {'items':items,'next_cursor':items[-1]['id'] if len(items)==limit else None}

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
        try: result=await service.history(kind,pixiv_id,before_version=before_version,limit=limit)
        except MediaDenied as exc: raise HTTPException(403,str(exc)) from exc
        if result is None:raise HTTPException(404,'Archived work not found')
        return {'items':result,'next_cursor':result[-1]['version'] if len(result)==limit else None}

    @router.get('/api/library/novels/{pixiv_id}/body')
    async def body(pixiv_id:str,version:int|None=Query(None,ge=1)):
        try: content=await service.novel_body(pixiv_id,version_no=version)
        except MediaDenied as exc:raise HTTPException(403,str(exc)) from exc
        except FileNotFoundError as exc:raise HTTPException(404,'Novel body not found') from exc
        except (OSError,ValueError) as exc:raise HTTPException(503,'Novel body cannot be read') from exc
        return Response(content,media_type='text/plain',headers={'Cache-Control':'private, no-store'})

    @router.get('/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}')
    async def media(kind:Namespace,pixiv_id:str,version_no:int,file_id:int):
        try: data,mime=await service.media(kind,pixiv_id,version_no,file_id)
        except MediaDenied as exc:raise HTTPException(403,str(exc)) from exc
        except FileNotFoundError as exc:raise HTTPException(404,'Media not found') from exc
        except (OSError,ValueError) as exc:raise HTTPException(503,'Media cannot be read') from exc
        return Response(data,media_type=mime,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'})
    return router
