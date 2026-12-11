# Migrations

## 20261116_support_mms_parliamentary_cycles.sql

Allows MMS (`house=3`) cycles to store Parlimen/Penggal without meeting or dates.
Other houses still require those fields. A unique index prevents duplicate MMS
Parlimen/Penggal rows. No existing data is changed or seeded.

Apply with the target database configured in `DATABASE_URL`:

```sh
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -f migrations/20261116_support_mms_parliamentary_cycles.sql
```

The migration is transactional and can be rerun. Applied and verified on dev
on 2026-11-16; not applied to production.
Updated cycle jobs write directly to DB; backend/frontend changes are still
needed to display MMS correctly.

Rollback: before seeding MMS, restore NOT NULL on `meeting`, `start_date`, and
`end_date`, then drop `api_parliamentary_cycle_mms_shape_check` and
`api_parliamentary_cycle_mms_session_unique`. After seeding, review dependent
sitting links first; do not delete referenced cycles.

## 20261117_set_sitting_updated_at_on_insert_and_update.sql

Sets `updated_at` on both INSERT and UPDATE, including direct DB ingestion.
Adds a current-time default and replaces the old UPDATE-only trigger.
Existing timestamps and historical NULL values are not backfilled.

```sh
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -f migrations/20261117_set_sitting_updated_at_on_insert_and_update.sql
```

Applied and verified on dev on 2026-11-17; production is pending.
Transactional and safe to rerun. Rollback: restore the UPDATE-only trigger and
remove the column default; timestamps already recorded remain intact.

## 20261210 author timestamps and official Parliament history

Apply these in order:

```sh
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -f migrations/20261210_01_add_author_updated_at.sql
psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 \
  -f migrations/20261210_02_create_parliament_history.sql
```

Both are transactional and rerunnable, with 10-second lock and 60-second
statement timeouts. Applied and verified using `.env` and `.env.prod` on
2026-12-10. Neither migration imports source data or changes speech matching.

The first adds non-null timezone-aware `updated_at` columns to `api_author` and
`api_author_history`. Existing rows receive the initial migration timestamp;
this is the start of timestamp tracking, not a reconstructed historical edit.
The shared trigger stamps inserts and actual data changes using statement time.
Identical updates/imports preserve the old timestamp, as do timestamp-only
writes. A child history update does not change the parent author's timestamp.
Rerunning preserves all non-null timestamps.

The second creates the empty internal `api_author_history_parliament` table,
with original name, birth date, PRU (`term`), constituency name, optional resolved
area, role, and nullable existing author ID. Author/area foreign keys prevent
invalid references when IDs are resolved. Original CSV fields are stored in
`source_row` JSONB. The unique pair `(source_row, source_occurrence)` preserves
genuine duplicate source rows while preventing duplicates on identical reruns.
Unresolved people remain stored with NULL `author_id`.
The same timestamp trigger applies. There is no source-record-key/reference
column and no invented service-date columns.

Verification used temporary clones of the actual table shapes, then rolled back:
insert timestamps (including explicit NULL), changed-value updates, no-op
updates, timestamp-only writes, source-occurrence uniqueness and positive-term checks passed.
Both migrations were rerun and existing IDs/timestamps and row counts compared.
Each target retained 2,018 authors and 4,162 histories; the new table has zero rows.
Existing data fields, history date constraints and speech links were preserved.
New-column API serialization should be checked before exposing the new metadata;
the API application is not modified by these migrations.

Rollback: only drop the Parliament table while empty and unused. Drop the three
new timestamp triggers before removing timestamp columns, then drop
`public.set_author_data_updated_at()` after no trigger references it. Do not
remove original author/history records or alter existing speech references.

The final source-row-preserving schema is consolidated into migration 02; no
migration 03 is needed. It supports fresh creation and reruns against the earlier
empty-table version. It fails transactionally if existing rows lack original
source metadata, rather than inventing it. Existing dev/production changes are
retained; consolidation does not roll back either database. Changed source
content is treated as a new claim; missing previous claims are retained.

## Author aliases (2026-12-11)

`20261211_01_create_author_alias.sql` creates the empty internal
`api_author_alias` table. Apply `20261210_01_add_author_updated_at.sql` first for
the shared timestamp function. This migration is transactional and rerunnable.
It does not import aliases or rename authors. Applied and verified in development
on 2026-12-11; it has not been applied to production.

| Column | Purpose |
| --- | --- |
| `id` | Generated record ID. |
| `author_id` | Required existing `api_author.new_author_id`. |
| `name` | Alternative personal name, without changing the canonical name. |
| `source` | Origin, e.g. `parlimen` or `previous_author_name`. |
| `updated_at` | Insert or actual data-change time; unchanged writes retain it. |

Case-insensitive duplicate names for the same author are prevented. The same
name can belong to multiple authors: matching must retain every owner and use
existing dated history, leaving competing active owners unresolved. Aliases do
not establish service dates. Deleting a referenced author requires resolving
its aliases first; no cascade silently removes them.

Before changing a canonical author name, preserve the old name as an alias with
`source=previous_author_name`. Official name variants can use `source=parlimen`.
Alias insertion, official-name selection and author master/seed updates are
separate data work; this schema migration does not perform them.

The maintained speech matching paths load aliases separately from the configured
database; existing author API responses are unchanged. Until the table exists,
the alias reader returns an empty set. Other connection/query errors propagate.
Deploy the migration and alias-aware matcher before populating aliases and
renaming authors. Roll back the empty unused table only; retain populated aliases
while canonical names depend on them.

The development data step is
`data_migrations/20261211_preserve_author_names.py`. It previews by default and
uses `--apply` to preserve the four verified old names as aliases. It checks
canonical identities, rejects stale snapshots, is rerunnable, and uploads the
same three report files to the development Parliament prefix. It does not
rename authors or update master/seed CSVs. Four aliases were inserted in
development on 2026-12-11. Canonical official-name adoption remains pending
deployment of the alias-aware speech matcher.
