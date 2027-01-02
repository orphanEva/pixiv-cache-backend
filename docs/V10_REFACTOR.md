# V10 refactor — checkpoints 1–10 (not deployable)

Baseline: `da6864721c2959a3e1b80169bd03514d8b30b5f7` from `codex/mcp-server`.
Target: `main` after all V10 integration and migrations have been tested.
Do not start this development branch against the V10 or production V9 database;
its legacy default application entrypoint is deliberately still the V9 entrypoint. A standalone V10 entrypoint now exists for isolated acceptance testing, not cutover.
No production migrations, Redis cleanup, deletion or deployment are part of this checkpoint.

## Implemented in this checkpoint

- `sql/schema_v10.sql`: byte-for-byte copy of the migration package's fresh-install DDL, kept distinct from the legacy initialization script.
- `app/models/v10.py`: isolated SQLAlchemy metadata and 11 mappings, local PKs for works/series/versions, author counters, single version-file index, subscription and resource ledger. No removed DB content fields.
- `ArchiveRepository`: author upserts with source precedence, namespace-safe work identity, version pointer integrity, file registrations with relative paths, author counters, tag/series updates. Files are registered only after materialization; caller must provide lease, transaction and publish/recovery handling. Remote mapper unchanged; old token remains comparable.
- `SubscriptionRepository`: one-time main-account direct-follow discovery state, disabled bookmark-only author subscription, images-and-novels related-follow default for newly created subscriptions; existing choices and migrated unknown evidence preserved. Caller must authenticate direct-follow evidence.
- `TransparentStorage`: supported PNG per-file lossless codec and original ancillary chunks, exact JPEG restoration, original DB hash immutable, manifest stored hash and pixel hash; crash order payload → manifest → optional deletion, `flock` per version. Delete disabled unless direct caller explicitly opts in. Minimum savings includes metadata overhead. No PNG animation/palette/interlace/high-bit-depth conversion in this checkpoint; these remain raw. Restore temporary files currently use platform temporary directory; bounded in-memory decode scratch and production concurrent request integration remain to be built. Real libjxl integration is not verified here; stub codec tests do not simulate libjxl color conversions.
- `CompressionQueue` / `CompressionService`: V10 namespace, bounded active IDs, separate normal/backfill lanes, 3:1 fairness, fencing, expiry/reclaim, pause and bounded DB keyset scan. Scan does not advance beyond full queue; historical page count uses each version. Single worker invocation keeps originals. Continuous worker lifecycle, retry/backoff and cursor persistence not wired yet. Post-commit hook is connected to the isolated V10 archive service.

- `LibraryRepository` / `LibraryService` / `make_library_router`: keyset standalone/series/author lists, namespace-qualified work and history, explicit current pointer, on-demand novel body, registered ID media, access check before and after decoded-cache reads. 512 MiB bounded LRU, lazy TTL eviction, four decode slots and duplicate-request coalescing. Router is not mounted; large streaming media, tag/stat endpoints, pagination polish and production startup guard still pending.

- `ArchiveService`: injected V10 orchestration. Fast path checks current version and registered file presence/size (including compressed-only manifest references), skips remote and download for active complete works, and enqueues version files. Explicit primary recheck compares old token, optional remote still-image byte hashes, and publishes new immutable versions only after successful materialization. Short DB transactions; Redis work lease plus bounded local flock stripes; no remote account writes. Compression enqueue occurs only after commit, and a queue exception is recoverable by the backfill. Primary denial updates existing work status without deleting content; auxiliary and auth failures cannot globally mark it. Missing local registration/files return needs_repair; repair implementation is still pending. For novel inline images, conservatively defer any loss of previously registered image names, quarantine only known uncommitted candidates under the work lock and checked DB pointer, and never automatically discard a directory after an uncertain commit. This can defer a legitimate remote inline deletion until explicit reconciliation. The isolated service is not mounted or invoked by V9 workers.

- `DiskAdmissionPolicy`: configurable 2 TiB / 1 TiB / 500 GiB free-space thresholds on the archive filesystem. In automatic download admission, defer secondary-author images below 2 TiB, all images below 1 TiB, and all archive downloads below 500 GiB. Exactly meeting a threshold is allowed. Treat unknown legacy authors conservatively for secondary capacity. New related-follow subscriptions default to images and novels, but dispatch must keep their image downloads gated until real codec integration and safe original cleanup are verified. Bookmark-only subscriptions remain disabled and existing/migrated category choices are never bulk-reset. This is a standalone rule: V10 scheduler and actual mount/volume identity verification still need integration. Denials must retain queued work and cursor; reads, existing files and compression must not be stopped by the rule.

- `SyncService` / `ArchiveDispatchQueue` / `SyncControl`: isolated V10 one-page scheduler step for author, own bookmark and own following subscriptions. Validate configured primary identity, cursor owner/visibility/position and page ownership. Only direct-follow authors expand public following once, and only those authors' public bookmarks are collected; bookmark owners receive disabled subscriptions without further exploration. Source choices and account-pinned cursors are preserved in SQL. Queue handoff deduplicates by account + Pixiv namespace + ID, bounds active work and uses Redis-time lease/fencing; a missing pause flag means paused. Pause is atomic with queue admission/claim; SQL page evidence already in flight may finish, but incomplete pages keep their cursor. A bounded per-page accepted identity set avoids endlessly replaying completed prefixes when queue capacity is less than a page. Disk/readiness admission checks new identities before handoff; existing DB identities may enter the local skip/compression path. Deferred lanes retain their cursor and rotate with other unfinished lanes. No work/source relation is written. V9 cursor formats restart from the beginning, and scans currently traverse full lists each cycle for safety; incremental frontier and periodic full-scan optimization, scheduler backoff, archive consumer revalidation and Redis durability configuration remain release gates. No V9 worker/router is changed. The actual scheduler loop, server-side pause/resume API and consumer-side disk/mount validation remain to be wired. Profile and series steps below are now implemented.

- `AuthorProfileService` / `AvatarStorage`: primary-only read of basic name/account/description and transient avatar URL, bounded HTTPS Pixiv CDN download without redirects, validated static JPEG/PNG/WebP, bounded pixels/bytes, content-addressed relative paths and atomic publication. Failed or unavailable avatars preserve the prior valid path. Authenticated local avatar route returns checked bytes only, and authors list exposes a local URL, not the upstream URL or absolute path. Optional profile lane runs with author sync; keyset missing-profile backfill includes disabled bookmark-only authors. Runtime injection of paced HTTP transport, persisted backfill cursor, live codec/endpoint validation and cleanup of superseded avatar files remain pending. No profile statistic fields or DDL changes.

- `SeriesRepository` / `SeriesSyncService`: novel/manga namespaces, authoritative listing order, author counters only on new series, current remote member list merged without deleting old membership. Manga chapters may be actual illustrations. Archive registration and revalidation link preobserved members even when detail omits a series ID; list-derived order wins over detail. Verified main-account bookmarks with expand-series enabled and verified Web followed-series create independent subscriptions (including legacy novel watchlist support), preserve existing disabled choices and pin direct evidence; unknown legacy series origins do not invent direct-follow or direct-bookmark evidence. Explicit series discovery persists a bounded member-ID list in existing scan-state JSON, then accepts bounded queue batches and advances the index only after admission. Disk gate and pause defer, existing archive identities are eligible for local skip/compression. No new tables, no remote mutation. Remote series mapper still uses bounded full-list legacy calls; chapter owner/type conflict, missing reliable author identity, or malformed metadata fail closed. Runtime worker and live integration testing pending.

- **Checkpoint 7: runtime wiring.** Explicit injected V10 ASGI factory and runtime assemble the local library, sync/series steps, primary-only archive consumer, compression workers and persisted profile/compression backfill cursors. Startup verifies schema marker, intended mount/root identity and Redis deployment/account/root binding without remote requests or DDL. Fresh Redis starts both controls paused; pause keeps jobs and cursors, with in-flight operations allowed to finish. Archive admission revalidates disk/mount, primary identity and snapshot author before materialization; intact local works bypass remote download. Delayed leased retry preserves queue capacity, with bounded failure attempts and durable primary/local ledger before terminal acknowledgement. Compression failures retain originals and held IDs; authenticated failure retry is explicit. Sync failure backoff keeps page checkpoints. Independent compression activation is disabled by default; even after activation original files are retained, so staging consumes extra disk space. The secondary-author image rollout remains blocked until source cleanup is verified. No changes to V9 startup, MCP branch or DDL.
- Runtime controls: `GET /api/sync/status`, `POST /api/sync/pause`, `POST /api/sync/resume`, `GET /api/compression/status`, `POST /api/compression/pause`, `POST /api/compression/resume`, `GET /api/compression/failures`, `POST /api/compression/failures/{file_id}/retry`. API-key authentication. Health readiness checks mount, Redis and schema marker. The five integration tests use actual service wiring and simulated dependencies; test initial pause, local skip, download → queue → codec → read, disk deferral, remote failure cooldown/recovery, transient retry, codec failure preservation, cursor backpressure, namespace binding and mount identity.

- **Checkpoint 8: isolated production assembly.** `app/v10_boot.py`, `app/core/v10_config.py`, `Dockerfile.v10`, `docker-compose.v10.yml`, `.env.v10.example` wire real client constructors, independent async SQLAlchemy sessions, explicit Redis URL and shared V10 pacing, FFmpeg/JXL executables, graceful cleanup and guarded archive volume. No V9 global settings or session/Redis factory is used. Legacy adapters only accept optional dependency injection; existing default behavior is preserved. New Redis must have healthy AOF and noeviction and must be empty on initial binding; an existing bound deployment must match account, database endpoint/name, and mounted archive root. Sync and codec both disabled by default, fresh Redis paused, no hidden Pixiv calls. Real database / Redis / codec integration and Docker build remain unverified in this environment. At checkpoint 8, primary-only; checkpoint 9 adds bounded archive-only helpers. Remote bookmark/follow mutations remain absent. See `V10_DEPLOYMENT.md`.

- **Checkpoint 9:** Up to eight optional auxiliary accounts (four requested), distinct tokens/IDs, public-only fresh work archive path, independent SDK/download transport and authentication cooldown, shared aggregate pacing and upstream cooldown across the primary/helper pool. Main-account discovery supplies explicit positive visibility evidence. Unknown/private, complex/inline, animation and existing-work rechecks remain primary-only; helpers never generate primary negative observations and never rotate across helpers after denial or limiting. Queue payload flags are backward-compatible, with pending recheck upgrades. Added bounded periodic primary work rechecks and eligible missing resource dispatch, paginated ledger reads and cursor-based authenticated manual requeue. Existing local repair cooldown is respected; manual recheck does not inflate spaced negative evidence. Unknown-owner, author/series and auxiliary/old-account ledger rows are viewable but not dispatchable yet. Production remains disabled by default; no schema or MCP branch changes.

- **Checkpoint 10: verified original reclaim.** An explicit separate reclaim flag (default false) triggers a real-codec synthetic acceptance test in the production startup path. No database/Redis/archive access by the codec test itself. Compression first publishes payload and sealed manifest with file/directory fsync; reclaim independently revalidates the persisted bytes, compares original DB SHA256 and original PNG metadata/native pixel hash, fsyncs committed payload/manifest, verifies the same registration and live queue lease, confirms mount and file fingerprints, and unlinks only the registered original through a pinned directory fd. Interrupted operations before unlink keep the original. Legacy unsealed sidecars with a raw file are upgraded after exact comparison. JPEG reconstruction remains byte exact; PNG reconstruction retains pixel samples and original non-IDAT chunks, not the original PNG bitstream. First page, works with <=2 images, unsupported PNG layouts/large files, hashless and insufficient-saving assets stay raw. Per-version manifests also memoize unsupported/insufficient-saving decisions; incremental backfill skips structurally registered finished work instead of re-encoding it. Full authenticated audit is bounded and read-only with respect to media; history reads derive eligibility from the historical file registration. Compressed-only audits cannot independently reconstruct the old PNG bitstream hash; manifest seal is a corruption detector, not backup or authentication. Actual cjxl/djxl binaries are absent from this development host; real-codec integration test skipped, no original deletion in production, secondary image rollout still gated. See V10 deployment preparation.

## Tests and release gates

First checkpoint isolated tests use SQLite and fake Redis, and a reversible codec stub. Test original ancillary chunks and native/RGBA samples, preserve source on failed verification or publication, handle interrupted manifest publication, reject path escape, skip unsupported PNGs, detect compressed corruption, preserve historical versions when Pixiv IDs overlap, author count and discovery rules, queue deduplication/leases/fairness/backpressure. 56 focused V10 tests passed at checkpoint 7; checkpoint 8 adds 19 startup/configuration tests. The combined focused V10 and selected legacy adapter regression run passed 120 tests at checkpoint 8 124 at checkpoint 9, and 132 passed / 1 real-codec test skipped at checkpoint 10 (sandbox SOCKS proxy variables removed to avoid missing socksio in the test environment; V10 Dockerfile installs SOCKS extras) (SQLite, fake Redis, stub codec and local ASGI). The legacy regression was stopped after 153 of 553 collected tests, with 3 failures; all three also fail on the untouched V9 baseline in this environment (two HTTPX SOCKS dependency failures and one legacy statistics-cache failure). The next legacy statistics test did not finish. This is not a full regression pass. Production MySQL 8.0.22 and real libjxl must be covered by integration tests before enabling source cleanup.

## Remaining implementation (do not merge before these pass)

Checkpoint 7 supersedes the earlier pending runtime wiring notes. Checkpoint 8 adds the production configuration/entrypoint, explicit V10 rate limiter/account transport, and Redis persistence checks. Specifically still required: full-scale resource recheck verification and manual local repair / author-series requeue, subscription policy changes on queued jobs, real MySQL/Redis/libjxl integration, mount-loss testing during actual materialization, compressed-file audit and proven safe original deletion, efficient incremental scans and legacy/frontend compatibility. The injected app is not a production boot command. Periodic compression scans may revisit compressed or ineligible files; optimize before full-scale backfill.


1. Finish archive repair/reconciliation, novel inline deletion semantics and resource ledger; wire the isolated skip/refresh and post-commit hook into V10 workers, integrating account-local rate limits and read access policy. Replace obsolete DB-dependent repositories and call sites. Verify author counters across moves and series reconciliation.
2. Wire V10 author avatar/profile backfill, subscription/series steps and runtime scheduler/consumer; implement incremental frontier and failure backoff. The isolated author/follow/bookmark step, durable cursor, producer-side disk gate and Redis pause/queue are implemented; wire pause/resume API and live consumer admission, archive and recheck services. No remote mutations. Preserve already queued tasks and do not advance a cursor over deferred jobs.
3. Media resolver and bounded decode cache, full real PNG/JPEG color/metadata and fault tests; wire compression queue after archive commit and backfill scanner, continuous lease renewal/backoff; no automatic raw deletion on first boot. Real storage capacity accounting and integrity audit.
4. Mount and finish the local-only library router (tag/stat endpoints, streaming large media, pagination), dashboard and requeue; remove obsolete runtime routes, account migrations, relation graph, sources and AI processing; retain Ugoira conversion. Preserve existing security/rate-limit and queue fairness behavior.
5. V10-only startup guard, new Redis namespace/database and default paused sync/compression, simple configuration and Docker dependencies, isolated MySQL/Redis integration and full regression. Keep `codex/mcp-server` unchanged; merge only complete verified V10 to `main`. Do not auto-execute DDL or delete old databases/Redis/metadata/media.

### Checkpoint 11: local library query contract

Exact actual-category standalone browsing (illust no longer implicitly includes
manga/ugoira); separate series and bounded ordered chapter pages with missing
chapters and null order preserved; bounded batched current cover lookups, with
access-checked registered media URLs; exact numeric Pixiv ID search, translated
tag search/filter and page-local tag counts; author detail, stable ID cursors
with lookahead. Overview and original-file registration statistics are separate
read-only background cached queries, with no startup scans, no forced refresh,
one SQL refresh slot per API process and stale-on-error behavior. The storage
statistic is logical provenance size, not compressed physical occupation.
No schema, Redis key, archive, legacy/MCP or production deployment changes.
See V10_DEPLOYMENT.md for the API contract. Frontend, real MySQL performance,
large streaming media and the remaining sync/repair work are pending.

Checkpoint 11 selected V10 + legacy adapter regression: 136 passed, 1 real-codec test skipped. SQLite/fake Redis; production MySQL performance unverified.

### Checkpoint 12: incremental work discovery

Per-scope, per-lane ordered frontier (60 IDs, 16 minimum), with a seven-day
end-to-end sweep. First V10 scans replay complete archives into the normal
local verification/compression handoff; no trusted imported V9 frontier.
Incremental mode accepts the whole boundary page, matches all previous IDs
in contiguous observed order across page breaks, and only skips queue
publication for matching active, current-version-registered anchor works.
Malformed envelopes, changed scope, expired or lost plans and mutable partial
pages fail closed or restart from the head. Partial acceptance never commits
a new frontier; completed lane frontier commits independently, and a gated
image lane no longer starves periodic novel updates. Following/series scans
remain full. Remote offset mutation or unseen changes behind the ordered
boundary cannot be ruled out, and periodic sweeps provide eventual recovery
when remote service and local policies allow. No schema, Redis layout,
production files, or deployment changes. See V10_DEPLOYMENT.md.

Checkpoint 12 selected V10 + legacy adapter regression: 144 passed, 1 real-codec test skipped; no live Pixiv or production MySQL/Redis requests.

### Checkpoint 13: explicit local repair and resource requeue

Manual current-version audit/repair queue flag, backward-compatible with
old payloads. Local failure ledger batch requeue and targeted work endpoint,
pending upgrade, incompatible running conflict, explicit local cooldown
bypass; primary identity/pause/disk/mount/lease/registration guards retained.
Verified remote snapshot token, type and author must still match. Only
damaged registered image/novel body candidates fetched via bounded existing
CDN transport, no redirects; exact original hash/size required. Local
valid raw with a broken compressed entry needs no download. Raw publication
is atomic, fsynced and fenced under version lock; retire the per-file
manifest entry after durable raw, preserve orphan compressed payload.
No immutable historical version or file registration changed. Ordinary
archive fast path remains cheap; raw reads verify known SHA256. Whole
manifest corruption, missing registration/hash/directory, changed remote
version, damaged unsupported media and historical repair remain held for
reconciliation. Non-work/other-account/unknown-owner ledger rows remain
inspectable. No new DDL, production rollout or archive backup.

Checkpoint 13 selected V10 + legacy adapter regression: 153 passed, 1 real-codec test skipped; simulated remote transport, isolated SQLite and fake Redis.


### Checkpoint 14: bounded registered media streaming

Raw registered files are verified sequentially and streamed in bounded
chunks from pinned descriptors; raw bytes are excluded from the decoded
LRU. HTTP GET/HEAD and single byte ranges enable seeking without a
whole-file buffer; compressed-only images retain verified decoding and
use actual reconstructed lengths. Bounded admission and distinct decode
queue keys, repeated access/registration checks, mount fencing and handle
cleanup protect the read path. No WebSocket, schema or production changes.
Frontend proxy, real codec and live playback remain deployment gates.

Checkpoint 14 selected V10 + legacy adapter regression: 166 passed, 1 real-codec test skipped; final streaming test module: 15 passed (including two additional cases for PNG ranges and response cleanup). Isolated SQLite and fake Redis, no production requests.


### Checkpoint 15: retire V9 runtime and consolidate configuration

Remove unreachable V9 API / worker / service layer and its exclusive tests
and scripts; keep Git history, legacy SQL/documents for migration tracing
and unchanged MCP adapter. Retire old ORM classes and unused adapter
settings. Default container builds now run V10, while explicit V10 Compose
remains the safe operator command. Split out control router and shared
auth dependency; restore no-I/O API key check. New offline configuration
preflight validates primary + helper profiles without printing credentials.
CI now targets V10 disposable storage, real-codec and container tests.
No DDL, Redis key layouts, archive paths, compression policy, remote master
or MCP branch changes; no production deployment.

Checkpoint 15 local test accounting: complete remaining suite collected 407
tests (402 passed, 3 failed on the initial run, 2 skipped). All three failed
cases passed on targeted reruns: MCP's two subprocess tests require the
native dependency virtual environment; the new route inventory test now
uses OpenAPI paths. Final targeted runs: MCP server 8 passed and V10 cleanup
+ boot 24 passed. Thus 405 distinct cases passed across runs, two skipped
(real JXL tools and optional real services). Real FFmpeg offline conversion
passed. Docker/MySQL/Redis/codec CI job not run locally.

### Checkpoint 16: shared adapter cleanup and active writer fence

Retire remote bookmark/watch mutations and credential hot reload; App SDK
rejects non-read methods except OAuth refresh, Web identity is read-only.
Remove the obsolete environment account pool loader and implicit global
Redis connector. Keep V10's explicit primary plus helper profiles and
public-only evidence checks. Remove legacy backup freeze, unused preview
regeneration and remaining related fallback fields (35 to 24). Wire V10
work/queue leases to filesystem write guards using a task-local fence,
including the thread context and mounted storage admission. Add
regression tests for denied mutations, explicit Redis, queue claim loss,
known writer loss, mount admission and stale context. No schema, Redis
namespaces, compression eligibility, secondary image rollout, MCP or
production changes.

Checkpoint 15 GitHub Actions run 53245691925 subsequently completed:
unit 406 passed / 1 skipped (real JXL tools installed), real disposable
MySQL 8.0.22 and Redis integration 1 passed, and Docker build, standalone
MCP build, FFmpeg smoke, JXL version checks and Compose validation all
passed. This is CI validation, not production acceptance.

Checkpoint 16 local: 382 passed / 2 skipped in the non-stdio test suite,
8 standalone MCP server tests passed using the native virtual environment.
390 distinct tests passed; the optional disposable services and real JXL
tests were skipped locally. Latest CI pending at commit time.

### Checkpoint 17: gated secondary-follow image rollout

Checkpoint 16 GitHub Actions run 53246647126 completed successfully for unit,
disposable MySQL/Redis integration and container jobs.

Introduce an opt-in secondary-image flag (default off) requiring compression
and verified original reclaim. The production startup probe marks the live
gate verified; fresh Redis remains paused. Check the disk policy and an
atomic compression queue snapshot on discovery, series member dispatch and
archive worker download admission. Pause, full capacity or held compression
failures defer secondary images without discarding cursor state. Existing
subscription preferences, novels, direct author images, existing archive
handoff and original reconstruction rules remain unchanged. Add sanitized
configuration and status fields. No schema or production changes.


### Checkpoint 18: final backend API inventory and author policies

Checkpoint 17 GitHub Actions run 53247775498 passed all three jobs.
Add read/patch of existing local author subscriptions and explicit creation
of a public subscription for known archived authors without one. Serialize
policy edits against in-flight source pages, preserve relationship discovery
evidence, restart changed scopes at the head, never drop existing jobs or
alter global pause. Add strict patch validation and test the exact HTTP route
allowlist and API-key OpenAPI security. Categorize Swagger operations and
document the complete frontend handoff. MCP source, DDL, and production remain
unchanged. Frontend adaptation and cutover acceptance are still required.
