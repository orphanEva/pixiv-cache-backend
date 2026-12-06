# Pixiv Cache Web · Amore Library

Standalone Vue 3 + Vite frontend, served by Nginx. The backend is on `codex/mcp-server` of the same repository. This branch contains no Python services, workers, database schema, or Redis container. Both checkouts are independently deployable.

## Docker (Linux, same host as the backend)

The backend should already be running and have the dashboard API endpoints. Check its actual bind address and port; the current backend Compose default is 127.0.0.1:18081. Upgrade the backend in its original project directory per its docs/DASHBOARD.md, keeping all data and Compose project identity. Do not create a second backend.

In this frontend directory:
```sh
cp .env.example .env
# Edit WEB_BIND_ADDRESS to the host's EasyTier IP for remote access.
docker compose config --quiet
docker compose up -d --build web
docker compose logs --tail 100 web
```
The default local URL is http://127.0.0.1:18082/ (also /dashboard redirects to /). The frontend uses host networking so it can proxy the host's loopback backend. PIXIV_BACKEND_URL must be a reachable HTTP(S) origin without a path or trailing slash. Set WEB_BIND_ADDRESS to a specific local VPN/LAN IP to allow that network only. Avoid exposing this service to the public Internet; use a trusted private network or HTTPS reverse proxy. If binding to 0.0.0.0, ensure host firewall restriction; for health check use a specific bind IP instead.

The login asks for the backend API_KEY, stored only in browser memory and sent to the same-origin proxy. Never store it in the frontend .env or build args. No MySQL/Redis credentials are required here. /healthz checks Nginx only, not the backend.

For subsequent UI updates:
```sh
git pull --ff-only
docker compose up -d --build web
```
Backend changes require rebuilding only the backend service in the other checkout. No backend restart is needed for a UI-only update.

## Local development (optional)

Node 22, npm install, npm run dev, then http://127.0.0.1:5173. Set PIXIV_BACKEND_URL in local .env to override Vite's proxy. npm run build produces dist/. A committed package-lock.json is not yet available; the first successful dependency installation should generate and commit it.

## Features

Library search, works/authors/series, source controls, sync and archive queue center, media jobs, logs, and manual/automatic AI request staging. Queue history is limited by backend Redis TTL; sync lists are cursor-based, not complete global snapshots. Actual LLM/Drama3 execution and audio playback remain a future phase. No UI monitoring action changes the existing Pixiv rate limiter.
