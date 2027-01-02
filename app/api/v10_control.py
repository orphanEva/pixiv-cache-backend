"""V10 queue/sync/compression control routes, separate from local reads."""
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Path
from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from app.api.v10_auth import require_api_key
from app.core.errors import ArchiveStorageError, PixivUnavailableError
from app.repositories.v10_archive import V10Conflict


class AuthorSyncPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool | None = None
    include_novel: StrictBool | None = None
    include_illust: StrictBool | None = None

    @model_validator(mode="after")
    def validate_changes(self):
        if not self.model_fields_set or any(getattr(self,k) is None for k in self.model_fields_set):
            raise ValueError("Provide at least one boolean preference, without null")
        return self


class RemotePauseAcknowledgment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Literal["challenge","operator_pause"]
    reviewed: StrictBool


def make_control_router(runtime, api_key):
    ops=APIRouter(dependencies=[Depends(require_api_key(api_key))])

    @ops.get('/api/auth/check',tags=['auth'])
    async def auth_check():
        return {'authenticated':True}

    @ops.get('/api/monitor',tags=['monitor'])
    async def monitor(limit:int=Query(30,ge=1,le=100)):
        return await runtime.monitoring(limit)

    @ops.get('/api/sync/status',tags=['sync'])
    async def status():return await runtime.status()

    @ops.post('/api/sync/pause',tags=['sync'])
    async def pause():return {'paused':await runtime.set_sync_paused(True)}

    @ops.post('/api/sync/resume',tags=['sync'])
    async def resume():
        try:return {'paused':await runtime.set_sync_paused(False)}
        except (ArchiveStorageError,ValueError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.post('/api/sync/remote/acknowledge',tags=['sync'])
    async def acknowledge_remote_pause(body: RemotePauseAcknowledgment):
        if not body.reviewed:
            raise HTTPException(409,'Operator review required before acknowledging remote pause')
        try:return await runtime.acknowledge_remote_pause(body.reason)
        except (ArchiveStorageError,ValueError,PixivUnavailableError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.get('/api/sync/authors/{author_id}',tags=['sync'])
    async def author_sync(author_id: str=Path(pattern=r'^[1-9][0-9]{0,31}$')):
        result=await runtime.author_preferences.get(author_id)
        if result is None:raise HTTPException(404,'Author not found')
        return result

    @ops.patch('/api/sync/authors/{author_id}/{restrict}',tags=['sync'])
    async def patch_author_sync(restrict: Literal['public','private'], changes: AuthorSyncPatch,
                                author_id: str=Path(pattern=r'^[1-9][0-9]{0,31}$')):
        try:
            result=await runtime.author_preferences.patch(author_id,restrict,changes.model_dump(exclude_unset=True))
        except (ValueError,V10Conflict) as exc:raise HTTPException(409,str(exc)) from exc
        if result is None:raise HTTPException(404,'Author not found')
        return result

    @ops.get('/api/resources',tags=['resources'])
    async def resources(limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0,le=100000),mode:Literal["remote","local"]|None=None):
        items=await runtime.rechecks.list(limit,offset,mode)
        return {'items':items,'next_offset':offset+len(items) if len(items)==limit else None}

    @ops.post('/api/resources/requeue',tags=['resources'])
    async def requeue(limit:int=Query(100,ge=1,le=100),after_kind:str|None=None,after_id:str|None=None,mode:Literal["remote","local"]="remote"):
        if not runtime.allow_sync:raise HTTPException(409,'Sync rollout is not enabled')
        try:
            runtime.mount.check()
            return await runtime.rechecks.dispatch(manual=True,limit=limit,after_kind=after_kind,after_id=after_id,local=mode=="local")
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.post('/api/resources/repair/{kind}/{pixiv_id}',tags=['resources'])
    async def repair_work(kind:Literal['novel','illust'],pixiv_id:str):
        if not runtime.allow_sync:raise HTTPException(409,'Sync rollout is not enabled')
        try:
            runtime.mount.check()
            result=await runtime.rechecks.repair_work(kind,pixiv_id)
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc
        if result is None:raise HTTPException(404,'Archived work not found')
        return result

    @ops.get('/api/compression/status',tags=['compression'])
    async def compression_status():return await runtime.compression.queue.status()

    @ops.post('/api/compression/pause',tags=['compression'])
    async def compression_pause():return {'paused':await runtime.set_compression_paused(True)}

    @ops.post('/api/compression/resume',tags=['compression'])
    async def compression_resume():
        try:return {'paused':await runtime.set_compression_paused(False)}
        except (ValueError,ArchiveStorageError) as exc:raise HTTPException(409,str(exc)) from exc

    @ops.get('/api/compression/audit',tags=['compression'])
    async def compression_audit(after_id:int=Query(0,ge=0),limit:int=Query(16,ge=1,le=32)):
        try:runtime.mount.check()
        except ArchiveStorageError as exc:raise HTTPException(409,'Archive mount unavailable') from exc
        return await runtime.compression.audit_batch(after_id,limit=limit)

    @ops.get('/api/compression/failures',tags=['compression'])
    async def compression_failures(cursor:int=Query(0,ge=0),count:int=Query(100,ge=1,le=500)):
        return await runtime.compression.queue.failed(cursor,count)

    @ops.post('/api/compression/failures/{file_id}/retry',tags=['compression'])
    async def compression_retry(file_id:int):
        if file_id<=0:raise HTTPException(422,'Invalid file ID')
        return {'requeued':await runtime.compression.queue.retry_failed(file_id)}

    return ops
