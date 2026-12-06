# Dashboard API and independent frontend

This backend serves authenticated JSON APIs only. The Vue 3 / Nginx UI lives on the same repository's `pixiv-cache-web` branch, built and deployed separately. No Node or UI assets are needed by this image. The former /dashboard HTML route has moved to the frontend (default port 18082).

## Upgrade

Keep the original backend checkout, Compose project name, .env, Redis volume and archive/log mounts. Never start a duplicate backend against the same queues. Back up MySQL, storage and Redis before upgrading. This branch includes the later followed-author/author-graph backend changes from the former combined branch. If the existing v9 DB has not received both targeted patches, follow README's unified deployment instructions: v9_followed_authors.sql then v9_author_graph.sql. Do not rerun fresh-install DDL. Review any local Compose overrides and existing Redis settings before restarting. Use the existing deployment rather than a new volume or project; stop obsolete standalone worker containers if migrating to the unified supervisor.

The default Compose API bind is 127.0.0.1:18081. The independent frontend on the same Linux host proxies that address via host networking. Configure its upstream if different. No backend API key is embedded in its image.

## API contract

All below require X-API-Key (except existing health endpoints). No CORS changes are needed with the same-origin Nginx proxy.

- Existing /api/library, /api/sync, /api/ops, /api/media-jobs routes continue to provide library, sources, archive and media controls.
- GET /api/dashboard/queues/sync: status (queued/running/succeeded/failed) and cursor; bounded Redis SCAN, non-snapshot, no exact global count. Old retained hashes are included.
- GET /api/dashboard/queues/archive: status, page, page_size; existing archive index, local metadata, discovered title/author fallback. No new remote Pixiv fetches. Success history follows existing Redis TTL (default 7 days); permanent results are available in the library.
- GET /api/dashboard/logs: whitelisted component, level, limit; sanitised fields from recent structured logs.
- GET/PUT /api/dashboard/ai/settings: independent annotation_mode and audio_mode (manual by default).
- GET/POST /api/dashboard/ai/requests and DELETE /api/dashboard/ai/requests/{request_id}: Redis staging, version-bound requests. Up to 100 IDs per request; 2000 entries maximum; no LLM, Drama3, or automatic execution is enabled.

Sync succeeded means a scan job finished, not necessarily all archives downloaded; complete=false indicates continuation. Queue monitoring does not consume jobs, alter rate limits or change retry policy. No additional MQ dependency or dashboard-specific schema migration.

AI request staging is not a durable execution ledger. Before adding actual inference, migrate/revalidate staged requests against current version tokens and access status. Audio automation must depend on successful annotation.
