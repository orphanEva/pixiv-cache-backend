# V10 deployment preparation (not a cutover instruction)

Use only the independent V10 branch until all release gates pass. Do not run
the old default Compose file against the migrated database. Do not delete the
old database, Redis DB, archive metadata or images. The new process does not
perform migrations, initialize tables, clear Redis, or mutate Pixiv bookmarks/follows.

## Configuration

Copy `.env.v10.example` to `.env.v10` with mode 0600. Fill in the new MySQL
database URL (e.g. `pixiv_archive_v2`), unused nonzero Redis DB URL, primary Pixiv
ID and token, same-account cookie if using Web features, unique deployment ID
and existing/new API key. URL-encode credentials. No live credentials should
be committed. Keep both enable flags false. The source account is primary-only
at this checkpoint; no auxiliary-account downloading yet.

The deployment ID is a stable, non-secret identifier, generated once, e.g.
`openssl rand -hex 16`. It must exactly match the contents of
`/data/pixiv/.pixiv-v10-volume`. On the production host only, **after confirming
the external disk is actually mounted** (e.g. `findmnt --mountpoint /data`
and `mountpoint -q /data`), create the marker manually with that ID, refusing
to overwrite an existing marker. The process never creates the marker or the
archive mount directory. The Compose bind exposes only /data/pixiv, preserves
the migrated absolute storage paths, refuses automatic host directory creation,
and tests the marker even if a bind mount was accidentally made from a fallback
system-disk directory. For bare-metal Python the default mount point is /data.
The marker is not a backup or filesystem health guarantee.

Redis: choose an unused database on a standalone Redis server, with AOF enabled,
healthy AOF writes and noeviction. The first V10 binding refuses a nonempty DB;
subsequent starts require the exact same deployment/account/database/path.
Read-only CONFIG GET, INFO, PING plus normal V10 command/Lua permissions are
required. AOF settings are checked, not edited by the app. Logical Redis DBs
share instance-wide persistence and memory policy; do not change a shared
server config just for V10 without considering other services. Redis Cluster
(DB 0 only) is not supported by this deployment recipe.

## Build and future isolated acceptance testing

After reviewing this checkpoint, Docker build alone is safe with respect to
the application databases; it does not start a container:
```sh
docker compose -f docker-compose.v10.yml build api
```

**Do not start against production yet.** The following is the intended
entrypoint for later acceptance in a disposable schema and Redis DB, or a
user-approved read-only cutover rehearsal. Create the disposable schema
manually beforehand using the V10 DDL. Do not point a test database at the
production archive directory for write tests.

```sh
docker compose -f docker-compose.v10.yml up -d api
curl -fsS http://127.0.0.1:18081/health/ready
```

The service binds loopback port 18081; stop the old instance before any future
production port switch. External MySQL and Redis must be reachable from the
container. It will not automatically restart while this rollout is staged.

Initial boot checks schema version, mounted archive and unique Redis binding;
they do not authenticate to Pixiv. Both sync and compression are disabled by
default. Turning a rollout flag on does **not** automatically resume a fresh
Redis deployment; authenticated POST to the corresponding resume endpoint is
also required. Existing pause flags persist across restarts when the rollout
is enabled. Setting an enable flag false forces that group paused. Stop/pause
does not delete jobs. Rebuilds/startup do not delete raw images. Compression
currently retains original files, increasing storage use. Do not enable it for
a full archive until the safe-original-cleanup release gate passes.

The legacy frontend is not yet adapted to the V10 API; not all old endpoints
are implemented. The old branch and default Compose are preserved.

## Release gates still open

Real MySQL 8.0.22 + real Redis + actual cjxl/djxl round trips, Docker build,
archive integrity audit, safe raw cleanup and crash recovery, disk exhaustion
and live mount loss, periodic remote recheck/manual queue controls, complete
library/frontend compatibility, and full regression. These are not completed
by creating the entrypoint. No secondary author image rollout or automatic
raw deletion is enabled in this checkpoint.
