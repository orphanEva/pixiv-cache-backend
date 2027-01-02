"""Isolated V10 ASGI factory. Explicit injected runtime; never import V9 app."""
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from app.api.v10_library import make_library_router
from app.api.v10_control import make_control_router
from app.core.errors import ArchiveStorageError
from app.repositories.v10_archive import ArchiveRepository


def create_app(runtime,*,api_key,start_workers=True,verify_dependencies=None,close_dependencies=None):
    @asynccontextmanager
    async def lifespan(app):
        try:
            if verify_dependencies:await verify_dependencies()
            await runtime.initialize()
            if start_workers:await runtime.start()
            yield
        finally:
            try:await runtime.stop()
            finally:
                if close_dependencies:await close_dependencies()

    app=FastAPI(title='Pixiv Cache V10',version='10.0.0',lifespan=lifespan)
    @app.middleware('http')
    async def archive_guard(request,call_next):
        if request.url.path.startswith(('/api/library/','/media/')):
            try:runtime.mount.check()
            except ArchiveStorageError:return JSONResponse({'detail':'Archive mount unavailable'},status_code=503)
        return await call_next(request)

    app.include_router(make_library_router(runtime.library,api_key))

    @app.get('/health/live',tags=['health'])
    async def live():return {'status':'ok'}

    @app.get('/health/ready',tags=['health'])
    async def ready():
        if not runtime.initialized:raise HTTPException(503,'V10 not initialized')
        try:
            runtime.mount.check()
            await runtime.redis.ping()
            async with runtime.sessions() as session:
                await ArchiveRepository(session).assert_schema()
        except Exception as exc:raise HTTPException(503,'V10 storage, schema or queue unavailable') from exc
        return {'status':'ready'}

    app.include_router(make_control_router(runtime,api_key))
    return app
