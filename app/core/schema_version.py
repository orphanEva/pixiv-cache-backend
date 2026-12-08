from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

EXPECTED_SCHEMA_VERSION = 9


class SchemaVersionError(RuntimeError):
    pass


async def read_schema_version(engine: AsyncEngine) -> int:
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text("SELECT version FROM schema_version WHERE id = 1")
            )
            value = result.scalar_one_or_none()
    except Exception as exc:
        raise SchemaVersionError(
            "pixiv_archive schema version cannot be read; initialize the current "
            "DDL or run the required manual SQL upgrade"
        ) from exc
    if value is None:
        raise SchemaVersionError("schema_version row id=1 is missing")
    return int(value)


async def ensure_schema_version(engine: AsyncEngine) -> int:
    actual = await read_schema_version(engine)
    if actual != EXPECTED_SCHEMA_VERSION:
        raise SchemaVersionError(
            f"pixiv_archive schema version mismatch: expected "
            f"{EXPECTED_SCHEMA_VERSION}, got {actual}. Run the manual SQL upgrade "
            "before starting this application version."
        )
    return actual


async def ensure_author_graph_schema(engine: AsyncEngine) -> None:
    """Fail fast on an old v9 layout rather than letting sync jobs fail later."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT author_graph_depth FROM sync_sources LIMIT 0"))
            await conn.execute(text("SELECT source_author_id, target_author_id, relation, last_seen_at FROM author_relations LIMIT 0"))
            if engine.dialect.name == "mysql":
                result = await conn.execute(text(
                    "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='sync_sources' AND COLUMN_NAME='type'"))
                if "followed_authors" not in str(result.scalar_one_or_none()):
                    raise SchemaVersionError("followed_authors enum is missing")
    except Exception as exc:
        raise SchemaVersionError(
            "Existing v9 database requires sql/upgrades/v9_followed_authors.sql "
            "and sql/upgrades/v9_author_graph.sql before starting the unified service."
        ) from exc


async def ensure_resource_status_schema(engine: AsyncEngine) -> None:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT resource_type, resource_id, scope, status, failure_count, "
                                    "missing_count, next_check_at, last_queued_at, last_counted_at, series_refs "
                                    "FROM pixiv_resource_status LIMIT 0"))
    except Exception as exc:
        raise SchemaVersionError(
            "RESOURCE_STATUS_ENABLED requires manual sql/upgrades/v9_resource_status.sql"
        ) from exc
