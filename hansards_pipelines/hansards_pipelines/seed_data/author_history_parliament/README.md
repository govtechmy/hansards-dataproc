# Parliament author pipeline

Use `main.py` to read the official Parliament CSV from S3, match members to
existing authors, store their official records, and synchronize supported
birth-year corrections through the S3 author master and seed into the database.

## Quick start

Run commands from the repository root using the project's Python environment.
The `.env` file must contain `HANSARD_DB_URL` and `S3_DATAPROC_BUCKET`.
`AWS_REGION` is optional; the default is `ap-southeast-5`.

Use the standard AWS credential chain. For local SSO, select your profile outside
the code:

```sh
export AWS_PROFILE=<your-profile>
aws sso login
```

### Preview the whole flow

```sh
env/bin/python hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/main.py
```

Preview reads S3 and the database, then writes local reports. It does not change
database tables or S3 objects. It also works before Parliament records have been
ingested: their proposed state is modeled in memory for the birth-year checks.

### Apply to development

```sh
env/bin/python hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/main.py --apply
```

Apply updates the two tables described below, synchronizes supported author
corrections through S3, and uploads the source and combined reports.

### Options

| Option | Purpose |
| --- | --- |
| `--apply` | Perform development updates; otherwise preview only. |
| `--source-key <key>` | Use a specific official CSV in S3. Otherwise select the newest nonempty `source/.../official.csv` by S3 LastModified. |
| `--output <new-directory>` | Choose a new local report directory. Default: `outputs/<run-id>/` beside `main.py`. |
| `--upload-reports` | Upload preview source and reports to S3. Apply always uploads them. |
| `--env-file .env` | Specify the development configuration; defaults to `.env`. |

## Full flow

1. **Read the official CSV from S3 once.** Record its key, ETag and SHA-256 hash;
   use the same source throughout the run.
2. **Match members to existing authors.** Check names and PRU against existing
   history. Prepare one Parliament record per source row, including unresolved rows.
3. **Check birth-year corrections.** Model the proposed Parliament records in
   memory and identify corrections supported by independent identity evidence.
4. **Validate the author sync.** Read the S3 master and seed, regenerate the
   proposed seed, and check selected database authors before any writes.
5. **Load Parliament records.** With `--apply`, recheck the source and identity
   snapshot, then commit `api_author_history_parliament` changes.
6. **Synchronize authors.** Archive and verify changed author CSVs before
   replacing either active file. Update the master, regenerate the seed using
   the existing normalization/deduplication, and load affected authors from that
   seed into `api_author`. Verify the database result.
7. **Save one combined report.** Record old/new values, applied status and
   unresolved issues. Apply also uploads the official source and reports to S3.

When no author corrections are supported, the author CSVs and `api_author` are
left alone. The pipeline does not create authors or merge duplicate identities.

### Database destinations

| Table | What this pipeline does |
| --- | --- |
| `api_author_history_parliament` | Insert official source records; update supported mappings and typed fields on existing records. Preserve unresolved rows with nullable IDs. |
| `api_author` | Re-seed affected existing authors after supported birth-year corrections have passed through master and seed. |
| `api_author_history` | Read existing history as matching evidence; leave it unchanged. |

Names, author IDs, sex, ethnicity and speech links are not changed by this flow.
Database triggers maintain `updated_at` for inserts and changed rows; unchanged
rows retain their timestamps. Schema migrations live in the repository's
`migrations/` folder and are run separately.

## S3 locations

All paths below are in **`my.gov.parlimen.hsd-dataproc-bucket-dev`**.
Official input, master and seed CSVs are read from S3; there is no local official
CSV fallback or `--csv` option.

```text
canonical/
  master/
    author.csv
    archived/<UTC timestamp>/author.csv
    author_history_parliament/
      source/<run-id>/official.csv
      reports/<run-id>/
        summary.json
        changes.csv
        exceptions.csv
  seed/
    author.csv
    archived/<UTC timestamp>/author.csv
```

Run IDs use a UTC timestamp and suffix, for example `20261210T104004Z-b183fb71`.
Archive folders use the UTC timestamp without the suffix.

Before replacing active author CSVs, the pipeline archives their original bytes
and downloads the archives to verify them. All required archives must verify
before either active file is replaced. Active writes use the original ETags to
reject concurrent changes. Archive keys cannot be overwritten; their exact URIs
are recorded in the summary.

Source/report uploads also use new keys and verify downloaded bytes.
`summary.json` is uploaded last as the completion marker. A report upload without
that marker is incomplete. The uploader supports older AWS SDKs by sending the
same conditional-write precondition through a signed HTTP header.

To pin a particular official source:

```sh
env/bin/python hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/main.py \
  --source-key canonical/master/author_history_parliament/source/20261210T104004Z-b183fb71/official.csv
```

## Reports and next action

Open **`summary.json`** first. It shows preview/applied status, the stage,
counts and source details. Local reports are written under the ignored `outputs/`
folder unless `--output` is supplied.

| File | Contents |
| --- | --- |
| `summary.json` | Run ID, source key/hash, counts, stage, verification results, supporting identity/correction evidence and S3 report/archive locations when available. |
| `changes.csv` | Combined Parliament-table, S3 master/seed and author-table changes, with old/new values and `applied` status. |
| `exceptions.csv` | Ambiguous identities, mapping discrepancies and source quality issues. These do not necessarily reject the whole row. |

Preview writes `applied=No`. Apply changes a stage's rows to `Yes` only after its
commit and verification succeed. No manual CSV editing is required. No-change
runs have a header-only changes file. S3 receives the source, combined changes,
exceptions and summary. These same three report files are used locally and in S3.

After preview, inspect the changes and exceptions before choosing to apply. After
a successful apply, check the verification results and S3 locations in the summary.

### Incomplete runs

The Parliament-table load, S3 writes and author-table load are separate commits.
A later failure cannot roll back earlier completed stages.

A failed run exits unsuccessfully and saves `mode=incomplete`, the failed stage,
and changes already verified as applied. After failure, `applied=No` means that
stage was not verified complete; it does not prove every intermediate write was
rolled back. Inspect the report and current values before rerunning. A new
`main.py` run reads current values and makes a fresh plan.

## Matching and correction rules

### Author identity

`match_authors.py` normalizes titles, punctuation, connectors and explicit `@`
variants in source names while retaining royal name components such as Raja.
This does not add a name-alias table.

Every identity match requires existing `api_author_history` that overlaps the
source row's own PRU meeting intervals from the Dewan Rakyat parliamentary cycle
records. Support from another PRU cannot validate the row. A unique strong name
plus PRU overlap can match without constituency. Fuzzy matches require additional
membership or birth-year evidence as well as PRU overlap.

For shortened names that fall below the existing similarity thresholds, a separate
rule requires at least two substantial name parts in their original order, a
matching birth year, and non-derived dated constituency history in the same PRU.
It allows omitted parts and one repeated-letter spelling difference such as
Dollah/Dolah. It requires exactly one qualifying author. This rule applies only
to the official Parliament importer; it does not change speech matching or add
stored aliases.

Previously stored Parliament links cannot validate themselves. Matching uses
existing history for temporal support. Competing candidates remain unresolved;
the pipeline does not choose a person just because the name is the same.

Ordinary `derived_years_mentioned` history can support a unique strong name as a
weaker temporal fallback, labelled `matched_name_pru_derived`. It cannot resolve
competing exact names or historical areas. `unverified_derived_years_mentioned`
provides no temporal support.

### Constituencies and roles

Constituency helps resolve historical areas; it is not mandatory for a strong
author identity match. Multiple possible area IDs require period evidence.
Otherwise store NULL `area_id` and retain the original constituency label.
Supported spelling variants include Petrajaya/Petra Jaya, Ipoh Timur/Ipoh Timor,
and Kulim Bandar Baharu/Kulim-Bandar Baharu.

Undated roles are stored as official evidence, not converted into dated appointments.

### Birth years

Parliament birth dates take precedence for profile corrections only after a fresh,
independent name/PRU match backed by non-derived dated history. The proposed or
stored official mapping must agree with that identity.

Duplicate canonical name candidates, cross-term ID conflicts, unsupported
identities, impossible dates and inconsistent official birth dates are held and
reported. All stored official claims for the person are checked for conflicting
birth dates. Derived history alone cannot authorize a profile correction.

A birth conflict does not block storing the official membership record. Invalid
or impossible typed birth dates become NULL with a warning; the original value
remains in `source_row`.

### Existing mappings and new authors

An unresolved incoming match never erases a resolved stored mapping. A different
proposed author or area ID is reported and held rather than silently reassigned.
The full-flow report includes stored mapping discrepancies in `exceptions.csv`.

`cross_term_author_id_conflict` flags cases where the same normalized source name
and birth date resolve to different author IDs in different PRUs. Term overlap
does not authorize merging those IDs.

New-author insertion is not implemented: `api_author` requires ethnicity and sex
without defaults, and the official CSV supplies neither. Candidates are reported
without allocating IDs or inventing demographic values.

### Speech name aliases

`api_author_alias` stores alternative names under an existing author ID, with
`name`, `source` and `updated_at`. Its migration is
`migrations/20261211_01_create_author_alias.sql`. The speech matcher accepts
canonical names and aliases, retaining the same date/history checks and leaving
competing active owners unresolved. Source labels and canonical API records
are not rewritten during matching.

Before adopting an official canonical name, save the previous name as an alias.
The alias migration and matcher do not populate aliases or rename authors;
this Parliament pipeline still updates birth years only. Official-name updates
through master/seed need a separate data step after alias deployment.

## Source preservation and repeat runs

The required source columns are `YbName`, `Kawasan`, `TahunKehaliran`, `Pru` and
`jawatan`. Missing name/constituency or an invalid PRU fails parsing instead of
silently dropping a source row.

`source_row` JSONB preserves original field values, spelling, missing markers and
errors. `source_occurrence` numbers identical source rows within the file. The
unique pair `(source_row, source_occurrence)` preserves genuine duplicates while
making identical imports repeatable. Reordering rows or columns does not create
extra records. Identical duplicate lines cannot be individually distinguished.

The source provides no stable record IDs. Changed content is treated as a new
claim; old records absent from the latest file are flagged and retained. The
Parliament table accumulates evidence rather than replacing itself with the
latest file. A source correction may therefore need explicit replacement handling.

Later ID resolution updates the same stored source record. Unchanged records are
not written. The loader verifies that replaying the plan against stored rows
would produce no further changes before committing.

## Code structure

| File | Responsibility |
| --- | --- |
| `main.py` | Coordinate the complete preview/apply flow and combined report. |
| `import_members.py` | Read/parse the official S3 source and build the Parliament matching/load plan. |
| `match_authors.py` | Match authors and historical areas using names and PRU evidence. |
| `load_history.py` | Plan, load and verify `api_author_history_parliament` rows. |
| `update_birth_years.py` | Identify supported birth-year corrections; also provides a focused command. |
| `sync_authors.py` | Plan and apply archive → master → seed → selected DB author synchronization. |
| `upload_reports.py` | Upload and verify source/report artifacts in development S3. |
| `tests/` | Offline tests and opt-in database integration tests. |

Author synchronization reuses
`../author/load_author_csv_to_db.py`. Its optional selected IDs and expected
snapshot let this flow update only affected authors while preserving DB-only
records. Existing callers retain their default behavior.

### Focused commands

Use `main.py` for the full flow. These commands remain available when only one
part is needed; each previews by default.

| Command | Scope with `--apply` |
| --- | --- |
| `import_members.py --env-file .env` | Load only `api_author_history_parliament`. |
| `update_birth_years.py --env-file .env` | Correct supported birth years through archive → master → seed → DB, using existing Parliament mappings. |
| `sync_authors.py --changes <accepted-run>/changes.csv --env-file .env` | Synchronize an existing accepted correction report through master, seed and DB. |

Run each file with `env/bin/python` and its full repository path. The sync command
requires an adjacent `summary.json` whose source hash matches the selected official
CSV. Pin `--source-key` if newer official data has arrived. Its `--changes` input
is a correction report, not a local official source CSV or the full-flow combined
report.

Focused commands use the same three report files. Supporting details live under
`evidence` in `summary.json`. The importer includes its rows, identities, proposed
new authors and mapping audit there. The mapping audit compares stored IDs with
fresh PRU-validated candidates; retained stored mappings can differ from fresh
validation counts.

## Tests

Run offline tests:

```sh
env/bin/python -m unittest discover \
  -s hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/tests -v
```

These cover full-flow orchestration, preview before first ingestion, source and
identity changes, partial failures, matching, archives, scoped loading and reports.
They use fake or mocked AWS/database clients. Database integration tests are
skipped unless explicitly enabled.

To run the database tests against an isolated temporary table, with test rows
rolled back:

```sh
PARLIAMENT_TEST_ENV_FILE=.env env/bin/python -m unittest discover \
  -s hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/tests -v
```
