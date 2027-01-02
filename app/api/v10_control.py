"""V10 queue/sync/compression control routes, separate from local reads."""
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.v10_auth import require_api_key
from app.core.errors import ArchiveStorageError


def make_control_router(runtime, api_key):
    ops=APIRouter(dependencies=[Depends(require_api_key(api_key))],tags=['v10-control'])

    @ops.get('/api/auth/check')
    async def auth_check():
        return {'authenticated':True}

    @ops.get('/api/sync/status')
    async def status():return await runtime.status()

    @ops.post('/api/sync/pause')
    async def pause():return {'paused':await runtime.set_sync_paused(True)}

    @ops.post('/api/sync/resume')
    async def resume():
        try:return {'paused':await runtime.set_sync_paused(False)}
        except (ArchiveStorageError,ValueError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.get('/api/resources')
    async def resources(limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0,le=100000),mode:Literal["remote","local"]|None=None):
        items=await runtime.rechecks.list(limit,offset,mode)
        return {'items':items,'next_offset':offset+len(items) if len(items)==limit else None}

    @ops.post('/api/resources/requeue')
    async def requeue(limit:int=Query(100,ge=1,le=100),after_kind:str|None=None,after_id:str|None=None,mode:Literal["remote","local"]="remote"):
        if not runtime.allow_sync:raise HTTPException(409,'Sync rollout is not enabled')
        try:
            runtime.mount.check()
            return await runtime.rechecks.dispatch(manual=True,limit=limit,after_kind=after_kind,after_id=after_id,local=mode=="local")
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.post('/api/resources/repair/{kind}/{pixiv_id}')
    async def repair_work(kind:Literal['novel','illust'],pixiv_id:str):
        if not runtime.allow_sync:raise HTTPException(409,'Sync rollout is not enabled')
        try:
            runtime.mount.check()
            result=await runtime.rechecks.repair_work(kind,pixiv_id)
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc
        if result is None:raise HTTPException(404,'Archived work not found')
        return result

    @ops.get('/api/compression/status')
    async def compression_status():return await runtime.compression.queue.status()

    @ops.post('/api/compression/pause')
    async def compression_pause():return {'paused':await runtime.set_compression_paused(True)}

    @ops.post('/api/compression/resume')
    async def compression_resume():
        try:return {'paused':await runtime.set_compression_paused(False)}
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.get('/api/compression/audit')
    async def compression_audit(after_id:int=Query(0,ge=0),limit:int=Query(16,ge=1,le=32)):
        try:runtime.mount.check()
        except ArchiveStorageError as exc:raise HTTPException(409,'Archive mount unavailable') from exc
        return await runtime.compression.audit_batch(after_id,limit=limit)

    @ops.get('/api/compression/failures')
    async def compression_failures(cursor:int=Query(0,ge=0),count:int=Query(100,ge=1,le=500)):
        return await runtime.compression.queue.failed(cursor,count)

    @ops.post('/api/compression/failures/{file_id}/retry')
    async def compression_retry(file_id:int):
        if file_id<=0:raise HTTPException(422,'Invalid file ID')
        return {'requeued':await runtime.compression.queue.retry_failed(file_id)}

    return ops
