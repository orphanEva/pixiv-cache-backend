# V10 refactor — checkpoints 1–2 (not deployable)

Baseline: `da6864721c2959a3e1b80169bd03514d8b30b5f7` from `codex/mcp-server`.
Target: `main` after all V10 integration and migrations have been tested.
Do not start this development branch against the V10 or production V9 database;
its existing application entrypoint is deliberately still the V9 entrypoint.
No production migrations, Redis cleanup, deletion or deployment are part of this checkpoint.

## Implemented in this checkpoint

- `sql/schema_v10.sql`: byte-for-byte copy of the migration package's fresh-install DDL, kept distinct from the legacy initialization script.
- `app/models/v10.py`: isolated SQLAlchemy metadata and 11 mappings, local PKs for works/series/versions, author counters, single version-file index, subscription and resource ledger. No removed DB content fields.
- `ArchiveRepository`: author upserts with source precedence, namespace-safe work identity, version pointer integrity, file registrations with relative paths, author counters, tag/series updates. Files are registered only after materialization; caller must provide lease, transaction and publish/recovery handling. Remote mapper unchanged; old token remains comparable.
- `SubscriptionRepository`: one-time main-account direct-follow discovery state, disabled bookmark-only author subscription, novels-only related-follow default; existing choices and migrated unknown evidence preserved. Caller must authenticate direct-follow evidence.
- `TransparentStorage`: supported PNG per-file lossless codec and original ancillary chunks, exact JPEG restoration, original DB hash immutable, manifest stored hash and pixel hash; crash order payload → manifest → optional deletion, `flock` per version. Delete disabled unless direct caller explicitly opts in. Minimum savings includes metadata overhead. No PNG animation/palette/interlace/high-bit-depth conversion in this checkpoint; these remain raw. Restore temporary files currently use platform temporary directory; bounded in-memory decode scratch and production concurrent request integration remain to be built. Real libjxl integration is not verified here; stub codec tests do not simulate libjxl color conversions.
- `CompressionQueue` / `CompressionService`: V10 namespace, bounded active IDs, separate normal/backfill lanes, 3:1 fairness, fencing, expiry/reclaim, pause and bounded DB keyset scan. Scan does not advance beyond full queue; historical page count uses each version. Single worker invocation keeps originals. Continuous worker lifecycle, retry/backoff, cursor persistence and post-commit hooks not wired yet.

- `LibraryRepository` / `LibraryService` / `make_library_router`: keyset standalone/series/author lists, namespace-qualified work and history, explicit current pointer, on-demand novel body, registered ID media, access check before and after decoded-cache reads. 512 MiB bounded LRU, lazy TTL eviction, four decode slots and duplicate-request coalescing. Router is not mounted; large streaming media, tag/stat endpoints, pagination polish and production startup guard still pending.

## Tests and release gates

First checkpoint isolated tests use SQLite and fake Redis, and a reversible codec stub. Test original ancillary chunks and native/RGBA samples, preserve source on failed verification or publication, handle interrupted manifest publication, reject path escape, skip unsupported PNGs, detect compressed corruption, preserve historical versions when Pixiv IDs overlap, author count and discovery rules, queue deduplication/leases/fairness/backpressure. 15 focused V10 tests pass (SQLite, fake Redis, stub codec and local ASGI). The legacy regression was stopped after 153 of 553 collected tests, with 3 failures; all three also fail on the untouched V9 baseline in this environment (two HTTPX SOCKS dependency failures and one legacy statistics-cache failure). The next legacy statistics test did not finish. This is not a full regression pass. Production MySQL 8.0.22 and real libjxl must be covered by integration tests before enabling source cleanup.

## Remaining implementation (do not merge before these pass)

1. V10 archive service including skip / refresh / repair / partial novel inline asset preservation; integrate account-local rate limits, resource status and read access policy. Replace obsolete DB-dependent repositories and call sites. Verify author counters across moves and series reconciliation.
2. V10 author avatar/profile fetching and discovery/sync worker, subscribe/recheck and unified API; only main account explicit follow expands public following once; public bookmark work authors disabled by default; no remote mutations. Implement global automatic sync pause and resume with durable cursor.
3. Media resolver and bounded decode cache, full real PNG/JPEG color/metadata and fault tests; wire compression queue after archive commit and backfill scanner, continuous lease renewal/backoff; no automatic raw deletion on first boot. Real storage capacity accounting and integrity audit.
4. Mount and finish the local-only library router (tag/stat endpoints, streaming large media, pagination), dashboard and requeue; remove obsolete runtime routes, account migrations, relation graph, sources and AI processing; retain Ugoira conversion. Preserve existing security/rate-limit and queue fairness behavior.
5. V10-only startup guard, new Redis namespace/database and default paused sync/compression, simple configuration and Docker dependencies, isolated MySQL/Redis integration and full regression. Keep `codex/mcp-server` unchanged; merge only complete verified V10 to `main`. Do not auto-execute DDL or delete old databases/Redis/metadata/media.
