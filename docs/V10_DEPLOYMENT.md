# V10 deployment preparation (not a cutover instruction)

Use only the independent V10 branch until all release gates pass. Do not run
any V9 Compose file against the migrated database. Do not delete the
old database, Redis DB, archive metadata or images. The new process does not
perform migrations, initialize tables, clear Redis, or mutate Pixiv bookmarks/follows.

## Configuration

The optional offline command `python -m scripts.check_v10_config` validates
only the effective V10 settings, prints a redacted summary and never connects
to remote services or checks the mounted disk. The example comments list the
defaults for optional performance controls; copy only the settings you need.

Copy `.env.v10.example` to `.env.v10` with mode 0600. Fill in the new MySQL
database URL (e.g. `pixiv_archive_v2`), unused nonzero Redis DB URL, primary Pixiv
ID and token, same-account cookie if using Web features, unique deployment ID
and existing/new API key. URL-encode credentials. No live credentials should
be committed. Keep all four rollout flags false. The primary account alone discovers subscriptions and decides negative/recheck
status. Optional `V10_AUXILIARY_ACCOUNTS` JSON array accepts up to eight distinct
account IDs and refresh tokens, e.g.
```dotenv
V10_AUXILIARY_ACCOUNTS=[{"user_id":"123","refresh_token":"token1"},{"user_id":"456","refresh_token":"token2"},{"user_id":"789","refresh_token":"token3"},{"user_id":"987","refresh_token":"token4"}]
V10_ARCHIVE_WORKERS=5
```
Each helper is archive-only, without a Web cookie. A fresh work must be explicitly
confirmed public by primary discovery and independently confirmed public by the
helper detail response. Unknown/private works, existing/version rechecks, animations,
and novels with inline references use primary. Helper denials may be checked by
primary, never interpreted as primary evidence or retried across other helpers.
Helper auth failure defers the job and cools down only that helper. All clients
share the same global Redis pacing/cooldown/challenge gate; adding accounts does
not multiply the configured aggregate request rate. Do not configure duplicate
credentials or use accounts to bypass service restrictions. The normal archive
worker limit caps concurrent work, including primary and helpers.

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
does not delete jobs. Rebuilds/startup do not delete raw images. Compression defaults to retaining
originals. A separate `V10_RECLAIM_ORIGINALS=false` flag is now implemented;
do not enable until real-codec, isolated deployment and explicit release checks
have passed. When enabled with compression, startup rejects failed real-codec
acceptance and fresh Redis still starts the queue paused.

The legacy frontend is not yet adapted to the V10 API. The archived V9 branch
is preserved; the development branch default Dockerfile and Compose now also
point at V10. Always specify the explicit V10 Compose file to avoid loading
a local legacy docker-compose.override.yml.

## Release gates still open

Real MySQL 8.0.22 + real Redis + actual cjxl/djxl round trips, Docker build,
archive integrity audit, safe raw cleanup and crash recovery, disk exhaustion
and live mount loss, full-scale real remote recheck/manual queue integration (bounded work rechecks now implemented), complete
library/frontend compatibility, and full regression. These are not completed
by creating the entrypoint. No secondary author image rollout or automatic
raw deletion is enabled in this checkpoint.

## Recheck controls (checkpoint 9)
- Automatic: while sync is enabled and resumed, up to five verified primary
  work observations or active archives older than seven days are queued per
  minute, with a one-hour reservation. Bounded scheduling, no direct remote
  call from the scheduler. Inactive migrated author/series observations and
  unknown-author rows are displayed but not automatically dispatched.
- `GET /api/resources?limit=100&offset=0` (authenticated): non-recovered
  observations, all scopes, with pagination. No credentials returned.
- `POST /api/resources/requeue?limit=100` (authenticated): a single bounded
  page of eligible primary work observations; optionally pass
  `after_kind` and `after_id` from `next_cursor` to continue. Stop on paused,
  busy, or full and retry from the last accepted cursor. A running duplicate
  is reported as duplicate, not forcibly interrupted. Pending/delayed duplicate
  normal tasks are upgraded to recheck. Manual remote cooldown bypass never
  increases spaced failure counts prematurely, never skips global pacing,
  and does not override local repair cooldown.
- Only verified primary work status can change remote access. Local repair,
  auxiliary/old account, author and series observations remain for inspection.
  No server-side forced requeue of those categories yet, no deletion.

## Original reclaim and integrity audit (checkpoint 10)

The production image contains cjxl/djxl. After the Docker build, independently
run the disposable synthetic codec gate without attaching either databases or
the live archive:

```sh
docker run --rm --network none --entrypoint python pixiv-cache-backend:v10 -m app.storage.v10_codec_selftest
```

This generates synthetic PNG and JPEG inside container temp storage, compresses,
validates, simulates interruption before unlink, reclaims those **temporary test
files**, and verifies compressed-only decoding. It never accesses /data/pixiv
or the application DB/Redis. The default integration test is skipped when
actual cjxl/djxl are absent; reversible stub tests are not proof of real codec
behavior. Do not change the production flag or run any service yet.

When the later release gate passes, `V10_ENABLE_COMPRESSION=true` and
`V10_RECLAIM_ORIGINALS=true` are both needed, and compression must separately
be resumed. Each original is reclaimed only after the committed payload and
manifest are durably verified, PNG metadata and decoded samples match the
registered original, and the queue lease / file registration / mount are still
valid. An interrupted or failed check prior to unlink leaves the original.
There is no backup; later physical corruption cannot be repaired from the
removed original, and real power-loss durability depends on disk/filesystem.
PNG byte SHA in MySQL remains the original provenance hash; reconstructed PNG
has equivalent native pixels/metadata but may differ byte-for-byte. JPEG
returns original encoded bytes.

Same-version compression concurrency: workers capture bounded raw snapshots
under a shared version lock, then independently encode and round-trip verify
private copies without holding that lock. The exclusive lock is only used
to recheck file identity, publish the verified payload, and merge its entry
into the latest durable manifest. A competing commit for the same file is
verified rather than overwritten. Reclaim captures the committed entry and
payload, verifies a private copy outside the lock, then rechecks the selected
entry, raw/payload fingerprints, mount, durability and registration/lease
before unlink. A concurrent change to a different file does not invalidate
verification; a change to the selected file fails closed and is retried by
the existing queue. No lock, manifest format, database or Redis migration is
required. Parallel codec work uses temporary source/payload copies in addition
to the existing bounded staging and may increase transient disk/memory usage.

`GET /api/compression/audit?after_id=0&limit=16` (API key, up to 32 registered
images per call) returns per-file states, raw/compressed logical byte sizes and
a next cursor. It does not requeue, re-encode, repair or delete media. It verifies
raw hash if present, compressed payload hash, manifest seal and decode. On PNG
with raw present it additionally compares exact extracted metadata/native
sample digest. Hashless or corrupt files are reported separately. For
compressed-only legacy sidecars an unsealed flag is reported. Manifest seal
detects accidental corruption but is not a cryptographic signature or backup.
The scan uses one in-process audit slot, tests on synthetic samples first.
Structural backfill checks skip known successful/unsupported conversions, they
do not replace full audits. Temporary decode still uses bounded-by-image
software checks and OS temp files, not a persistent decoded image copy.

## Local library API (checkpoint 11)

All routes require the V10 API key and retain archive-mount checks. They are
local-only and do not start remote synchronization or read novel bodies while
browsing. There is no combined "all" listing or grouping parameter.

- `GET /api/library/works?kind=illust&limit=30`: exact actual type
  (`illust`, `manga`, `ugoira`, `novel`), excludes series members.
  Optional `author_id`, `q`, `tag` (exact original tag name), `tag_id`
  (local tag ID), and `status`. Numeric ASCII q searches exact Pixiv ID
  in the selected category; text searches title, caption, author name and
  original/translated tags. Does not search novel body. For the next page
  pass `before_id=next_cursor`.
- `GET /api/library/series?kind=novel&limit=30`: novel/manga series separately,
  optional author/q, descending local ID cursor. `cover_url` refers to the
  current registered first page/cover of the earliest accessible archived
  member with a cover (known chapter order first). Novel inline images do
  not substitute for covers. Work lists also supply `cover_url` where
  available. URLs use the existing protected media route; no decoding at list
  time. Missing or inaccessible cover is null.
- `GET /api/library/series/{kind}/{pixiv_id}?limit=100`: ordered members,
  including discovered missing chapters, known order before unknown.
  Forward the returned `next_cursor.after_order` (omit if null) and
  `next_cursor.after_work_id` to advance; no cursor on the last page.
- `GET /api/library/authors` and `GET /api/library/authors/{author_id}`:
  basic information, local avatar and per-category author counters.
  Authors list searches name/account or exact numeric ID.
- `GET /api/library/tags?limit=30&q=...`: original/translated name substring
  search; ascending local ID paging via `after_id=next_cursor`, including
  unused tags (works=0). Counts use only the selected page of tags, not a
  global popularity sort over all tag relations.
- `GET /api/library/stats`: overview (work types/status, unique archived
  chapter and standalone counts by type, author, tag, series and version
  counts); background cache TTL 5 minutes. No file-table scan.
- `GET /api/library/stats/storage`: independent background cache TTL 30
  minutes; a single file-table aggregation splits total/current/historical
  registered file counts and original byte sizes. It is NOT actual physical
  disk usage, compression savings or file integrity. No file walks.
  Both statistics APIs return 503 + Retry-After on a cold cache, then
  `measured_at` and `stale` when a snapshot exists. One refresh at a time
  per API process across both categories, 120s client query deadline,
  retry delay after failure, stale snapshot retained. No automatic query
  at application startup and no forced refresh endpoint.
- All lists use one lookahead row to suppress false next cursors on exact
  page boundaries. Results are live keyset pages, not a frozen snapshot.

The new contract is intentionally not the V9 frontend contract. Frontend
adaptation and real MySQL EXPLAIN/latency tests are required before cutover.
Text substring searches may scan many rows; no new full-text index or DDL.
Large media streaming is implemented in checkpoint 14 below; browser and
production integration remain release gates.

## Incremental work discovery (checkpoint 12)

The first V10 pass of an author-work or bookmark lane is still an end-to-end
scan. Imported V9 frontiers and older V10 partial-scan state are not trusted
as V10 overlap evidence. This deliberately replays local archives and feeds
the compression queue without downloading complete existing works again.
No change to the V10 DDL; the existing `frontier_json` contains a versioned
scope (primary account, source type, target, visibility, enabled categories,
series expansion and author discovery class) and per-lane entries:

- Head: at most 60 distinct IDs in observed order, not an ID maximum or set.
- Last successful end-to-end scan time, most recent lane completion time,
  completion mode and number of accepted pages.
- An incremental scan can stop only after the complete previous ordered head
  matches contiguously (at least 16 IDs), including across page boundaries.
  Missing/invalid/too-small/expired anchors or changed scope require full
  traversal. For bookmark order, newly bookmarked old work IDs are accepted.
- Every page, including the boundary page, must be fully processed before
  the next cursor or frontier is committed. During retry, a changed pending
  page or next cursor restarts the lane in full mode. The existing active
  queue and SQL evidence/lease checks still apply. No new Redis keys.
- For incremental runs only, previously observed anchor IDs may bypass
  Redis if the current SQL work is active, its current version/token
  registration is valid, and type/author still match discovery. This is
  not filesystem verification. Missing/nonactive/inconsistent/new IDs
  still use normal admission. Full scans hand off every item for existing
  local verification/compression; periodic primary rechecks remain separate.
- A full scan is due after seven days (or earlier if matching fails);
  overdue resumed incremental plans restart full. If a separate lane is
  deferred by disk/queue admission for longer than the subscription
  interval, completed due lanes may run again independently. The completed
  lane frontier is committed without waiting for a blocked sibling.
- The primary following list and one-time author following discovery
  still traverse their full lists. Series/followed-series sync is unchanged.
  Never infer unfollow/unbookmark/deletion from missing list items.

This is a bounded optimization, not a snapshot protocol: a list can change
behind the anchor or while offset paging is in progress. Such changes may
only be seen on a later complete traversal. Seven days is the normal full
scan due interval, not a hard availability guarantee when remote lists,
queues, disk capacity or authentication are blocked. Actual Pixiv ordering,
API envelope semantics and performance on live accounts remain unverified;
malformed/missing collection and pagination evidence does not seed a
frontier. The default endpoint adapter now reports this validation bit
without changing V9's queue/scan algorithm. Redis reset after starting V10
must not be treated as proof of completed handoffs; arrange full rescan
before relying on SQL frontiers. No new API or automatic production changes.

## Explicit registered-file repair (checkpoint 13)

Authenticated control endpoints, requiring enabled sync rollout and valid
archive mount. They publish jobs only and never directly contact Pixiv:

- `GET /api/resources?mode=local` or `mode=remote`: current account local or
  primary ledger; omitted mode still lists all scopes. Each observation
  includes failure count, safe error type and dispatchable flag (scope,
  category, known author eligibility; not a guarantee of remote access).
- `POST /api/resources/requeue?mode=local&limit=100`: bounded keyset page of
  unresolved local failures, including eligible unarchived failed jobs.
  Pass last accepted `next_cursor.kind` / `next_cursor.id` as after_kind /
  after_id to continue. If paused, full or repair_busy, retry without
  advancing beyond the last accepted row. Default mode=remote retains the
  previous primary-only negative recheck behavior.
- `POST /api/resources/repair/{kind}/{pixiv_id}`: explicitly audit and repair
  a single existing current work even without a failure row (namespace
  novel/illust). Missing work is 404. Pending normal jobs are upgraded to
  repair; an incompatible running job reports repair_busy, not success.
  Repeated repair requests deduplicate. Local cooldown bypass is explicit
  to manual repair, not automatic scheduler or regular remote recheck.

A repair job uses the main account only, respects pause, mount, disk admission
and shared request pacing. It audits current registered files locally, then
checks the authenticated remote snapshot matches the current registered
version token, category and author. For each damaged image/novel text file:
use exact raw bytes already present if possible; otherwise fetch only that
snapshot-scoped candidate into private scratch on the archive mount.
The downloader selects the registered page/name, allows only Pixiv CDN HTTPS
image URLs without redirects, and enforces a size bound. Under the existing
version lock, check SHA256 and original size, fsync, confirm the same DB
registration, work/queue lease and mount, then atomically restore the broken
logical original. Retire only that file's old compressed manifest entry
after the exact raw file is durable. The orphan compressed payload is not
deleted; later compression can safely replace it. Other files, version
numbers, original hashes and sizes are not modified. Every restored file is
audited; interruption before candidate publication preserves prior bytes; an
interruption between pages may leave individually repaired pages, not a
transaction across the whole filesystem. A failed recheck never fabricates
a new historical version or rewrites a registered hash. Valid hash-bearing
raw files are now checked when read, not only by size.

Explicit limitations: current versions only; missing DB registrations,
wholly missing version folders, malformed whole manifests, missing original
hash, unsupported damaged media (including Ugoira ZIP/metadata/MP4) or
changed remote token/type/author need reconciliation and remain failures.
No automatic recovery of historical data from a new version. A healthy
compressed-only PNG continues to be verified at pixel/metadata level, not
original PNG bitstream identity. A local exact-raw restoration does not
delete other data or bypass the original reclaim rollout. Held compression
failures can still require explicit compression retry.
Author/series ledger observations, old/auxiliary/unknown-account scopes and
resources lacking a known author remain inspectable but not dispatched.
No alternate account permission inference; negative lookup stays in primary
scope, local failure remains local. No archive backup is created. Production
tests and explicit operational reconciliation remain release gates.


## Registered media streaming (checkpoint 14)

The existing authenticated `/media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}`
endpoint supports GET and HEAD. GET accepts a single byte range (closed,
open-ended, or suffix); valid ranges return 206, invalid/multiple or
unsatisfiable ranges return 416 with Content-Range. HEAD returns the full
representation length and no body; Range is ignored for HEAD. If-Range
falls back to full GET because this endpoint exposes no HTTP validators.
Responses are private/no-store and advertise Accept-Ranges: bytes. A
reconstructed PNG uses its actual served length, not its original DB size.

Raw media uses a pinned, read-only regular-file descriptor and 256 KiB
chunks; neither the entire file nor Ugoira ZIP/MP4 is cached in RAM. First
access to a known-hash inode verifies its entire original SHA256 sequentially
under the shared version lock without loading the entire file. A bounded
4096-entry, five-minute fingerprint cache accelerates subsequent seeks.
The lock is released before sending; atomic original reclamation can
unlink the path while the already-open immutable inode finishes streaming.
In-place changes invalidate the stream. Hashless legacy raw files retain
size-only validation. Compressed-only eligible images reuse the verified
decode cache; raw cover files remain uncompressed. No WebSocket or
per-view extraction directory is needed (codec-private temporary files
are still used during reconstruction).

Per API process: eight admitted transfers, four concurrent decode loaders,
16 distinct pending decode keys, 512 MiB decoded-cache byte budget and
five-minute lazy TTL; decoded responses over 128 MiB are rejected. Limits
do not represent a total process RSS ceiling (decoder subprocesses, Pillow
and response buffers use additional memory). Saturation returns 503 with
Retry-After rather than queuing unlimited requests. Registration/access is
checked before sending, and again every 4 MiB or two seconds while actively
streaming, with the archive mount checked per chunk. Midstream revocation
or disk failure aborts the response; already transmitted bytes cannot be
retracted. No multi-range response, no changes to DDL, hash semantics,
Pixiv sync, Redis or production archive. The browser must send the existing
API key for every media request; native video playback through the frontend
proxy and real-codec/live storage latency are not yet verified.


## Checkpoint 15: release-boundary cleanup

The default deployment files now match the explicit V10 files. The old V9
HTTP application, obsolete API/service/worker modules, V9-only test suites
and operator scripts were removed; their history is preserved in Git. The
old SQL remains historical migration input, never the default. The only
production settings entrypoint is V10Settings; the old adapter fallback
config is reduced and no longer reads .env. V9 ORM definitions were
retired, retaining only shared work enums. The control router and shared
HTTP authentication dependency are now separated from ASGI assembly, with
a no-I/O /api/auth/check route. Existing V10 endpoint paths are unchanged.
The MCP adapter, its independent image and its tests were not modified;
V10 does not implement its old server contract.

CI is switched to V10 build and test targets, including a disposable
MySQL 8.0.22/Redis job and codec tools. CI execution and actual production
cutover remain separate gates. Never use old local override files or
delete MySQL/Redis/archives during preparation.

## Checkpoint 16: read-only transport and V10 writer fencing

The App and Web adapters no longer expose bookmark additions, series watch
writes, old multi-account environment profiles, hot credential reload or
standalone legacy preview regeneration. The App SDK transport blocks all
non-GET requests except an exact OAuth refresh-token endpoint request.
The Web identity verification is GET-only; existing reads of bookmarks,
following, watched series and inline assets remain available. Credentials
are loaded once at startup; change them by restarting the approved
deployment, not a hot account switch. The standalone MCP adapter is
unchanged and remains incompatible with the retired V9 HTTP operations.

A positive-pacing limiter without an explicitly injected Redis client now
fails closed: no implicit localhost Redis DB 0 connector remains. Production
uses only the validated V10 Redis URL. Existing primary/helper global
rate-limit buckets remain unchanged. Local request-gate rejection and upstream
rate limits no longer generate false account authentication failures. A verification
challenge remains a persistent global latch; remote task admission stops until
an operator has resolved the external condition and acknowledges the matching
local latch through the control API. Acknowledgement does not send any request,
clear cooldowns, or resume sync. Transient authentication failures use account
cooldown and subscription/job backoff rather than permanently pausing the
whole deployment; real primary credential/identity failures still pause sync.
Compression is independent of remote admission.

Legacy backup freeze/writer classes are removed. ArchiveService binds a
task-local V10 writer fence while holding the existing Redis work lease
and filesystem stripe lock. The fence checks current work ownership and,
when invoked by an archive worker, renews/verifies the queue claim as well.
Publication and DB registration reject a lost lease; local threaded
filesystem operations check known lease loss, and mount identity remains
checked. Production mounted materialization/repair candidate creation
requires the bound writer. This is not a cross-system atomic transaction:
an interruption after filesystem publication but before SQL registration
may leave an unregistered candidate for reconciliation. No automatic
deletion of uncertain candidates or existing archives is introduced.

## Secondary-follow image rollout (checkpoint 17)

`V10_ENABLE_SECONDARY_IMAGES=false` is the default. Explicitly enabling it
requires both `V10_ENABLE_COMPRESSION=true` and `V10_RECLAIM_ORIGINALS=true`.
The process must first pass the actual configured codec's startup
compression, interruption, reclaim, and reconstruction acceptance check.
The new gate is initially unverified in memory and is not persisted in Redis.
Both worker groups still start paused on a fresh deployment. Resume compression
first, then sync, only after isolated acceptance and explicit cutover approval.

The gate applies to new related-follow image/manga/ugoira downloads (including
series members) at dispatch and worker admission, and again before the actual
download. It defers rather than drops work when compression is paused, its
bounded queue is full (including running and delayed jobs), or any compression
job is held for operator inspection. Retry held jobs through the existing
compression control; admission resumes when the hold clears and capacity
allows it. The three existing free-space limits still apply: 2048 GiB for
secondary images, 1024 GiB for all images, 500 GiB for all archiving.
Existing completed archives can still be handed off locally, novels are not
blocked by this additional compression gate, and author subscription flags
are not overridden. Migrated authors with image sync disabled stay disabled.
Direct-follow discovery and no recursive exploration are unchanged.

`GET /api/sync/status` reports `secondary_images_enabled`,
`secondary_images_ready` and `secondary_images_reason`. Readiness refers to
this download admission check, not a promise that sync is running or that
every asset compresses. First pages, small groups and unsupported formats
still stay raw. The guard is a point-in-time check, not a reservation for
the bytes of an entire future work, and does not cancel in-flight work.
No production compression or original deletion is performed by this change.


## Local author preferences and frontend contract (checkpoint 18)

See [V10_API.md](V10_API.md) for the current categorized HTTP route inventory,
IDs, cursor usage and author policy controls. The authenticated local author
preferences API can configure known authors even while automatic sync is off.
It uses the existing subscription lease and SQL row lock, does not fabricate
follow evidence, never calls Pixiv and does not purge already dispatched jobs.
Editing preferences is a deliberate database mutation; do not exercise PATCH
against production during a read-only rehearsal. No schema changes.

## V10.1 runtime monitoring (no migration)

The authenticated GET /api/monitor?limit=30 reports actual active work and
account assignment from the single runtime process (not from the primary
queue-owner ID), plus bounded lists of ready/running/delayed queue entries.
Delay reasons are stored with fenced queue state. Old delayed entries may have
no recorded reason; their existing leases, attempts and scheduling remain.
Live progress is per completed page, not an estimated byte percentage.
Existing archived work checks need not use an account. Compression reports
local file IDs and measured payload sizes after successful publication.
Recent events are limited to 200, persisted best-effort in the dedicated V10
Redis DB with a 24-hour inactivity TTL; telemetry failure does not fail a job.
Active state resets on restart, queue state does not. Log errors include class,
numeric driver error (if present), and stack file/line/function only, not
arbitrary exception strings or SQL values. Repeated identical worker errors
are coalesced for 30 seconds. No schema, credentials or deployment flags change.

## Shared public-read account pool

The same bounded, round-robin slots now serve archive consumers, author
profile reads and public incremental author-work pages. A slot is exclusive
across these operations; its configured identity is checked before and after
a public author read. Helper authentication failure cools down that account
without pausing the primary. All existing global and per-account request
intervals remain unchanged. No new settings or database schema are needed.

Personal bookmarks, following, relationship discovery, series/watchlist
queries, manual rechecks and unknown/negative resource states stay with the
primary. A new work requires explicit public evidence; an automatic recheck
of an active plain novel/illust/manga can be attempted by a helper only when
no unresolved resource observation exists. The helper must pass the explicit
public detail check, author/identity and admission guards; any denial or
complex work falls back to primary for confirmation. Helpers do not record
negative access conclusions.

Author list initial scans and periodic full scans remain primary-owned. An
incremental author-work scan can use a helper only once a primary full
frontier exists. A reader identity is pinned in the durable lane plan; no
helper offset is passed to a different account. Empty, ambiguous visibility,
access-denied or unavailable pinned-account results restart at the primary
head, leaving the authoritative frontier intact. Successful helper scans
do not advance the authoritative full-scan timestamp or replace its anchor;
the seven-day primary full-scan policy still applies. No private collection
or relationship discovery work is routed through helper slots.

## 生产者、公共消费者及高低水位

- 主账号处理其关注列表、私有收藏、合集及完整权威作者扫描；辅助账号
  分担公开作者资料、符合条件的增量作者扫描及有公开访问证据的作品归档。
  初次完整扫描仍使用主账号，不混用不同账号的分页游标。
- `V10_ARCHIVE_CAPACITY` 同时为作品队列容量上限与高水位；可设 100000。
  `V10_ARCHIVE_LOW_WATERMARK` 默认容量的 30%，可设 30000。
  高水位停止新增发现、优先排空可运行的归档任务；低水位恢复。
  主账号在没有待执行的主账号生产任务或排空阶段可参与公开归档。
  私有或须主账号确认的任务不受这一角色约束。
- `V10_REQUEST_INTERVAL_SECONDS` 为各账号自身请求间隔（默认 2 秒），
  `V10_GLOBAL_REQUEST_INTERVAL_SECONDS` 为所有账号的合计请求间隔，
  未设置时等于前者。仅在服务允许的速率范围内配置；0 表示不设置额外
  合计间隔，不关闭共享 429 冷却、Retry-After 或人工暂停。
- 不需要重新迁移 MySQL、清空 Redis 或移动归档文件。
  新公共任务队列使用独立 Redis key，遵守原同步暂停状态。
