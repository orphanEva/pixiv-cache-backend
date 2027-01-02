"""Shared authentication dependency for every private V10 router."""
from fastapi import Security, HTTPException
from fastapi.security import APIKeyHeader
from app.core.security import authorized


api_key_header = APIKeyHeader(name="X-API-Key", scheme_name="LocalAPIKey", auto_error=False)


def require_api_key(api_key: str):
    async def auth(x_api_key: str | None = Security(api_key_header)):
        if len(api_key) < 32:
            raise HTTPException(503, 'API key not configured')
        if not authorized(api_key, x_api_key):
            raise HTTPException(401, 'Invalid API key')
    return auth
