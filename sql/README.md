# Database initialization

V10's only new-install DDL is `schema_v10.sql` (MySQL 8.0.22+). Execute it
only against a fresh isolated database after review. If V9-to-V10 migration
already committed to `pixiv_archive_v2`, do not run it again.

`pixiv_archive.sql`, `mysql-schema.sql`, and `upgrades/` are historical
V9-and-earlier SQL retained solely for migration tracing and rollback
reference. They are not V10 startup or deployment SQL. Never execute them
against the new schema. No DDL is executed by application startup.
