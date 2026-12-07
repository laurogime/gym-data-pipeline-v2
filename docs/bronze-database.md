# Python connectivity and the Bronze database

[Issue #16](https://github.com/laurogime/gym-data-pipeline-v2/issues/16) added a runtime connection module and reproducible Bronze definitions for the local PostgreSQL environment. [Issue #18](bronze-ingestion.md) adds a loader and the `source_manifest` schema upgrade. At that time, all 33 cases in the [definition of done](definition-of-done.md) were **Not run**; see the [current verification record](manual-pipeline-validation.md) for later evidence.

Prerequisites are [ADR-001](decisions/adr-001-database-selection.md), the [Windows PostgreSQL setup](local-postgresql-setup.md), and the [extractor's output contract](notion-workout-extraction.md). The recorded server baseline is PostgreSQL 18.7. Setup uses PostgreSQL 18 catalogs, including its NOT NULL constraint metadata.

## Physical design

`bronze.ingestion_runs` has one row per successfully persisted extraction run:

| Column | Definition |
| --- | --- |
| `run_id` | Application-supplied UUID primary key; no generated default |
| `started_at` | TIMESTAMPTZ, NOT NULL |
| `extraction_completed_at` | TIMESTAMPTZ, NOT NULL; must be at or after `started_at` |
| `recorded_at` | TIMESTAMPTZ, NOT NULL, DEFAULT CURRENT_TIMESTAMP (the transaction timestamp) |
| `source_manifest` | JSONB, nullable for legacy runs; records the database ID, data-source ID, and record count for each source on loader-created runs |

`bronze.source_records` has one observation of a Notion page within an ingestion run:

| Column | Definition |
| --- | --- |
| `run_id`, `page_id` | UUID, NOT NULL; composite primary key |
| `source_name` | TEXT, NOT NULL; exactly `exercise_entries`, `workout_log`, or `exercise` |
| `database_id`, `data_source_id` | UUID, NOT NULL; source-envelope lineage |
| `source_created_at`, `source_last_edited_at` | TIMESTAMPTZ, NOT NULL; source timestamp instants |
| `payload` | JSONB, NOT NULL; CHECK requires a JSON object |

The run foreign key uses `ON DELETE RESTRICT`. A page can appear once within a run and again in another run, including an unchanged observation. Bronze observations are not future Silver measurement versions; no comparison or checkbox-change rule is implemented here. There is no failed-run log or status column. The loader persists a complete run and all its observations in one transaction.

Store the **complete extracted record** in `payload`: page identity, original timestamp strings, parent, mapped property IDs/types/values, full relation/rich-text objects, Sets 1–3, nulls, incomplete pairs, completed checkbox, treadmill measurements, and archive/trash flags when supplied. Keep source-envelope database/data-source IDs in the dedicated columns. Synthetic integration tests compare every payload with an independent fixture and check typed lineage/timestamps against it.

The approved ingestion loader must:

- Derive typed metadata from the corresponding extracted record and source envelope.
- Verify page identity, source identity, parent lineage, and timestamp consistency between that metadata and its originating record/envelope.
- Reject inconsistent metadata before committing the ingestion transaction.
- Include independently defined negative tests for inconsistent metadata.

These metadata-consistency requirements were deferred from Issue #16 to Issue #18. The schema upgrade adds no cross-field JSONB constraints; see the [ingestion guide](bronze-ingestion.md) for validation, upgrade, and verification details.

JSONB preserves logical JSON values; it does not preserve original API bytes, whitespace, key ordering, or numeric spelling. The extractor output already maps approved fields and is not a complete original API response. See [PostgreSQL JSON types](https://www.postgresql.org/docs/18/datatype-json.html).

## Dependencies and runtime connection

From the verified V2 checkout, confirm the root and `origin` before continuing:

```powershell
$repoRoot = git rev-parse --show-toplevel
$repoRoot
git -C "$repoRoot" remote get-url origin
$python = Join-Path $repoRoot '.venv\Scripts\python.exe'
```

The origin must be `https://github.com/laurogime/gym-data-pipeline-v2.git`. Use the existing project virtual environment; do not install into global Python. The implementation environment uses Python 3.14.5. Runtime dependencies are pinned in [requirements.txt](../requirements.txt); [requirements-dev.txt](../requirements-dev.txt) includes them and retains pytest 9.2.0:

```powershell
& $python -B -m pip --isolated --disable-pip-version-check --no-cache-dir install -r (Join-Path $repoRoot 'requirements-dev.txt')
```

The approved runtime pin is `psycopg[binary]==3.3.9`. Its required transitive dependencies are installed with it; no ORM, pool, or migration framework is used. See [Psycopg installation](https://www.psycopg.org/psycopg3/docs/basic/install.html).

Use a clean process without other `PG`-prefixed settings. Configure the existing protected password file explicitly; do not print or parse its contents:

```powershell
$env:PGPASSFILE = Join-Path $repoRoot 'data\private\postgresql.pgpass'
```

Keep the unique passwords, Git exclusion, and directory/file ACL controls from the Windows setup guide. `connect_database(environment)` in [scripts/database.py](../scripts/database.py) requires an absolute password-file location and exactly one of:

| Argument | Database | Runtime role |
| --- | --- | --- |
| `"dev"` | `gym_v2_dev` | `gym_v2_dev_runtime` |
| `"test"` | `gym_v2_test` | `gym_v2_test_runtime` |

There is no default or administrator/owner option. All other `PG`-prefixed environment settings are rejected, including empty settings and `PGPASSWORD`, `PGSERVICE`, `PGHOSTADDR`, and `PGOPTIONS`. The function does not edit the process environment. This intentionally also rejects future/unneeded libpq overrides. Unset conflicting settings locally without publishing their values.

The module fixes hostname `localhost`, address `127.0.0.1`, port 5432, a five-second connection timeout, UTF8 client encoding, and a `pg_catalog` search path. It requires SCRAM authentication, disables TLS/GSS for this loopback-only connection, and supplies the password-file path directly to libpq. TLS protection is not claimed. Python never opens the file. See [libpq connection parameters](https://www.postgresql.org/docs/18/libpq-connect.html) and [environment settings](https://www.postgresql.org/docs/18/libpq-envars.html).

Before returning, it verifies database, session user, and effective user, then rolls back the read-only probe so the caller receives an idle connection with autocommit disabled. A failed probe closes the connection. Failures raise a fixed `DatabaseConnectionError` without raw driver details, connection strings, credential locations, or passwords. The timeout bounds connection establishment, not every future application query; there are no automatic retries.

```python
from scripts.database import DatabaseConnectionError, connect_database

try:
    with connect_database("test") as connection:
        identity = connection.execute(
            "SELECT pg_catalog.current_database(), current_user"
        ).fetchone()
except DatabaseConnectionError as error:
    print(str(error))  # Only the sanitized connection error is intended for reporting.
```

The caller owns connection closure and transaction boundaries. A Psycopg connection context commits on normal exit and rolls back on an exception, then closes. With manual lifecycle management, explicitly commit or roll back and close in `finally`. Group a run and its observations in one transaction; never commit a partial extraction. Later SQL errors remain driver exceptions: handle them without logging payloads, connection objects, or private details. See [Psycopg transaction management](https://www.psycopg.org/psycopg3/docs/basic/transactions.html).

## Owner-executed schema setup

**Issue #16 historical evidence:** the Lead Engineer created both Bronze schemas and independently inspected the test schema's definitions, ownership, constraints, and runtime grants; development setup returned exit code 0. The Lead Engineer later verified the Issue #18 manifest migration and development upgrade; see the [ingestion guide](bronze-ingestion.md) for that separate evidence and its limits. The implementation agent did not execute either setup. Before repeating the commands below, review the Python/SQL and confirm both Issue #14 databases, runtime roles, PUBLIC revocations, and CONNECT boundaries already exist. Run both environments' setup before the integration suite.

The non-login owners are `gym_v2_dev_owner` and `gym_v2_test_owner`. They have no superuser, database-creation, role-creation, replication, or RLS-bypass capability and no memberships in other roles. Runtime roles must not belong to either owner role.

The entry point is [002_bronze_permissions.sql](../sql/002_bronze_permissions.sql), which includes [001_bronze_schema.sql](../sql/001_bronze_schema.sql) using psql's file-relative `\ir`. Do not treat running 001 alone as complete setup. The entry point sets `ON_ERROR_STOP`, wraps both phases in one transaction, and bounds lock/statement waits. Do not add psql's `--single-transaction` around its existing transaction.

Locate PostgreSQL 18's psql, then execute the exact commands separately with the administrator's password entered interactively:

```powershell
$psql = (Get-Command psql.exe).Source
$setup = Join-Path $repoRoot 'sql\002_bronze_permissions.sql'
& $psql -X -h localhost -p 5432 -U postgres -d gym_v2_dev -W -v ON_ERROR_STOP=1 -f $setup
$LASTEXITCODE
& $psql -X -h localhost -p 5432 -U postgres -d gym_v2_test -W -v ON_ERROR_STOP=1 -f $setup
$LASTEXITCODE
```

Reproduction expectation: exit code 0 for each complete setup or compatible rerun. Recorded Lead Engineer results appear below. Other database names, non-administrator execution, or a non-loopback TCP endpoint fail before changes. The scripts verify ownership, types, column order/nullability/defaults, keys, CHECKs, enforcement flags, indexes, triggers/rules, and object grants before accepting existing definitions. Unexpected grants, memberships, extra relations/routines, or definitions require review; the scripts do not destructively recreate or silently adopt them. Constraint names and PostgreSQL's canonical definitions are deliberately checked strictly, so equivalent custom definitions may also require review.

For initial schema creation, 001 temporarily grants database `CREATE` to the chosen owner, switches to that owner to create its schema and tables, restores the administrator, and revokes the temporary grant before success. No owner database CREATE grant remains. Object management and runtime grants occur as the owner. Existing records are not updated, deleted, truncated, or rebuilt by setup. No PUBLIC or default-privilege grants are introduced.

Each runtime receives only `USAGE` on its environment's Bronze schema and `SELECT, INSERT` on both tables. It receives no UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER, MAINTAIN, schema CREATE, or owner membership. Table ownership controls ALTER/DROP. Issue #14 CONNECT restrictions remain unchanged. This append-only boundary applies to runtime roles, not administrators/owners, and **does not prevent adding a new page observation to an existing run**. Database owners and privileged local processes remain trusted.

## Offline and opt-in verification

Ordinary pytest execution skips every PostgreSQL integration case before its connection/file fixtures run. It neither connects nor reads the password file. Offline tests mock the driver and replace the environment with fictional settings; they cover explicit parameters, B12, identity failures, resource cleanup, credential-source rejection, and sanitized errors.

With the PostgreSQL integration opt-in unset, run the requested regression and offline checks:

```powershell
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests\test_extract_notion_workouts.py') (Join-Path $repoRoot 'tests\test_verify_notion_schema.py') -q
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests\test_database.py') (Join-Path $repoRoot 'tests\test_bronze_integration.py') -q
```

### Recorded Lead Engineer verification

The following records the Lead Engineer's completed execution on PostgreSQL **18.7**, as supplied for this evidence update. The implementation agent did not rerun database setup, real database connections, or administrator checks. The Issue #16 checks are separate from the 33 broader pipeline acceptance cases, which were **Not run** at that time. See the [current verification record](manual-pipeline-validation.md) for subsequent results.

| Execution | Actual result |
| --- | --- |
| Initial independent offline run | 787 passed, 34 skipped in 2.81 seconds |
| Initial PostgreSQL integration run | 32 passed, 2 failed in 3.12 seconds; both failures involved B03 password-file entry matching |
| Targeted B03 rerun after local credential configuration was corrected | 2 passed, 32 deselected in 0.55 seconds |
| Final combined run | 821 passed in 5.12 seconds |

The B03 correction changed only local credential configuration; implementation and database permissions were unchanged. No private credential details are recorded here.

The Lead Engineer executed this final command in Git Bash from the verified V2 root:

```bash
PGPASSFILE="$(pwd -W)/data/private/postgresql.pgpass" \
GYM_V2_RUN_POSTGRES_TESTS=1 \
.venv/Scripts/python.exe -B -m pytest \
  -p no:cacheprovider tests/ -q
```

Actual result:

```text
821 passed in 5.12s
```

The total comprises **739 existing Notion regression tests**, **48 offline database tests**, and **34 real PostgreSQL integration tests**. The Notion regression tests use synthetic/mocked inputs; this run did not perform live Notion workout extraction.

**Manual B09 also passed, separately from the 821 pytest cases.** One synthetic ingestion run and source record were committed. Repeated schema setup returned exit code 0; the complete ingestion-run row, source records, and captured schema metadata remained unchanged. Targeted synthetic-fixture cleanup committed successfully, and independent cleanup verification returned zero matching runs and records.

### Runtime integration checks: Lead Engineer only

Use the reviewed setup and protected PGPASSFILE. B03 needs matching password-file entries for the *negative* cross-database attempts, so an authentication failure cannot masquerade as a CONNECT denial. The owner may add these explicit entries locally, retaining the same unique password for each role across its two entries; no wildcard or extra CONNECT grant is needed. These examples are fictional:

```text
localhost:5432:gym_v2_dev:gym_v2_dev_runtime:FICTIONAL_DEV_PASSWORD
localhost:5432:gym_v2_test:gym_v2_test_runtime:FICTIONAL_TEST_PASSWORD
localhost:5432:gym_v2_test:gym_v2_dev_runtime:FICTIONAL_DEV_PASSWORD
localhost:5432:gym_v2_dev:gym_v2_test_runtime:FICTIONAL_TEST_PASSWORD
```

Recheck ACLs after saving. The agent must not inspect these local entries. Execute integration checks serially without other database work or pytest parallelism: negative DROP/TRUNCATE checks take locks, although they are rollback-protected. Development checks are read-only; all record-writing fixtures target `gym_v2_test` and independently verify database/runtime identity before writes.

```powershell
$env:GYM_V2_RUN_POSTGRES_TESTS = '1'
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests\test_bronze_integration.py') -q
Remove-Item Env:GYM_V2_RUN_POSTGRES_TESTS
```

The outcomes below come from the Lead Engineer's recorded executions above. The check descriptions also define what a reproduction must verify.

| Expectation | Check | Lead Engineer outcome |
| --- | --- | --- |
| B01 | Correct dev/test database, session/effective runtime user, and loopback endpoint | Passed in final integration execution |
| B02 | Successful test-runtime control, then direct invalid-password rejection (SQLSTATE 28P01, or specific server wording only when SQLSTATE is unavailable), plus the sanitized public error; the fictional file is removed and the environment restored | Passed in final integration execution |
| B03 | Both cross-environment connections specifically denied CONNECT; missing-password errors fail the test | Passed in targeted rerun and final integration execution after correcting local password-file matching |
| B04 | Full JSONB preservation for all three sources, independently specified lineage/timestamps, defaults, nulls, flags, rich text, relations, Sets 1–3, and measurements | Passed in final integration execution |
| B05 | Duplicate page within a run rejected | Passed in final integration execution |
| B06 | Same page in separate runs retained | Passed in final integration execution |
| B07 | Failure after partial insertion rolls back the run and records; a separate connection confirms both are absent | Passed in final integration execution |
| B08 | CREATE, ALTER, and DROP denied with SQLSTATE 42501 inside rollback-protected savepoints | Passed in final integration execution |
| B09 | Manual owner check below: repeat setup with interactive administrator authentication and compare complete synthetic rows, definitions, ownership, constraints, and permissions | Passed manually, including targeted cleanup and independent zero-count verification; separate from pytest |
| B10 | Missing run rejected with foreign-key SQLSTATE 23503 | Passed in final integration execution |
| B11 | UPDATE/DELETE on the generated run and TRUNCATE denied with SQLSTATE 42501; savepoints and outer rollback protect data even if authorization is wrong | Passed in final integration execution |
| B12 | Offline invalid environments rejected before the driver is called | Passed in final offline database execution |

Additional Issue #16 cases cover source-name, timestamp-order, and JSON-object constraints plus denial of either owner role to both runtime accounts. Its ordinary synthetic fixtures always roll back, and its tests do not perform Notion requests.

### B09: manual owner verification and targeted cleanup

**Passed by the Lead Engineer for Issue #16; not executed by the implementation agent.** The recorded historical outcome appears above. The following remains the reproduction and recovery procedure for B09, a manual integration check rather than a pytest case. For an Issue #18 repeatability check, first complete the manifest upgrade before capturing the initial snapshot: a snapshot spanning the upgrade is expected to differ. Run it serially after successful setup, with no concurrent schema or database work. Use only `gym_v2_test` and a newly generated synthetic run UUID. Keep that UUID locally until cleanup is confirmed; it is the only permitted deletion scope.

Administrator authentication must use psql's interactive `-W` prompt. **Never add the administrator password to PGPASSFILE, environment variables, command-line arguments, or repository files.** The runtime password file retains runtime entries only. Do not publish raw psql output or private paths.

#### 1. Commit one guarded synthetic fixture

Open a runtime psql session using the existing runtime password file, from the verified checkout with the variables above:

```powershell
& $psql -X -w -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_test -v ON_ERROR_STOP=1
```

Run the following in that session. Both identity guards must pass: the first protects insertion, the second protects commit. If a command fails, stop, issue `ROLLBACK;` if needed, and use only this generated UUID for recovery. Do not continue with a failed or uncertain commit.

```sql
\set ON_ERROR_STOP on
\set AUTOCOMMIT on
SELECT pg_catalog.gen_random_uuid() AS run_id \gset b09_
\echo Synthetic B09 cleanup run_id: :b09_run_id
BEGIN;
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'gym_v2_test_runtime'
       OR current_user <> 'gym_v2_test_runtime' THEN
        RAISE EXCEPTION 'Unsafe synthetic-fixture target.';
    END IF;
END;
$guard$;
INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at)
VALUES (:'b09_run_id'::uuid, '2026-01-03T00:00:00Z', '2026-01-03T00:01:00Z');
WITH synthetic(payload) AS (VALUES ($record${
  "page_id": "31000000-0000-4000-8000-000000000003",
  "created_time": "2026-01-02T03:04:05.000Z",
  "last_edited_time": "2026-01-02T03:14:05.000Z",
  "parent": {"type": "data_source_id", "data_source_id": "11000000-0000-4000-8000-000000000003"},
  "archived": false,
  "properties": {"exercise_name": {"id": "title", "type": "title", "value": [
    {"type": "text", "text": {"content": "Fictional B09 exercise"},
     "plain_text": "Fictional B09 exercise", "href": null}
  ]}}
}$record$::jsonb))
INSERT INTO bronze.source_records
    (run_id, page_id, source_name, database_id, data_source_id,
     source_created_at, source_last_edited_at, payload)
SELECT :'b09_run_id'::uuid, (payload->>'page_id')::uuid, 'exercise',
       '21000000-0000-4000-8000-000000000003'::uuid,
       (payload #>> '{parent,data_source_id}')::uuid,
       (payload->>'created_time')::timestamptz, (payload->>'last_edited_time')::timestamptz, payload
FROM synthetic;
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'gym_v2_test_runtime'
       OR current_user <> 'gym_v2_test_runtime' THEN
        RAISE EXCEPTION 'Unsafe synthetic-fixture commit target.';
    END IF;
END;
$guard$;
COMMIT;
SELECT (SELECT count(*) FROM bronze.ingestion_runs WHERE run_id = :'b09_run_id'::uuid) AS runs,
       (SELECT count(*) FROM bronze.source_records WHERE run_id = :'b09_run_id'::uuid) AS records;
```

Expected: a successful commit and counts `1, 1`. All fixture writes are test-only. The payload is an entire fictional extracted Exercise record; its typed timestamps and page/parent identity come from that record.

#### 2. Capture complete rows and schema state in runtime-session memory

In the **same runtime session**, run the query below. `to_jsonb(row)` captures every column, including the ingestion row's generated `recorded_at` and the source row's full payload. The catalog snapshot captures schema/table ownership and ACLs, column definitions/defaults/ACLs, constraint definitions and enforcement flags, indexes, triggers, rules, database privileges, and owner-role memberships. It reads no other run's records.

`\gset` stores the single result row in client variables instead of writing a response file. Leave this session open and idle afterward, with **this query as its most recent SQL**. PostgreSQL's [psql documentation](https://www.postgresql.org/docs/18/app-psql.html) explains that `\gset` with an empty query buffer reruns the preceding query; step 4 relies on that behavior.

```sql
WITH target AS (
    SELECT c.oid, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'bronze' AND c.relname IN ('ingestion_runs', 'source_records')
), schema_state AS (
    SELECT nspname, pg_get_userbyid(nspowner) AS owner, nspacl::text AS acl
    FROM pg_namespace WHERE nspname = 'bronze'
), table_state AS (
    SELECT c.relname, pg_get_userbyid(c.relowner) AS owner, c.relacl::text AS acl,
           c.relkind, c.relpersistence, c.relrowsecurity, c.relforcerowsecurity
    FROM pg_class c JOIN target t ON t.oid = c.oid
), column_state AS (
    SELECT t.relname, a.attnum, a.attname, format_type(a.atttypid, a.atttypmod) AS type,
           a.attnotnull, a.attidentity, a.attgenerated, a.attisdropped,
           a.attcollation, a.attacl::text AS acl, pg_get_expr(d.adbin, d.adrelid) AS default_expression
    FROM target t JOIN pg_attribute a ON a.attrelid = t.oid
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE a.attnum > 0
), constraint_state AS (
    SELECT t.relname, c.conname, c.contype, c.convalidated, c.conenforced,
           c.condeferrable, c.condeferred, pg_get_constraintdef(c.oid) AS definition
    FROM target t JOIN pg_constraint c ON c.conrelid = t.oid
), index_state AS (
    SELECT t.relname, c.relname AS index_name, i.indisunique, i.indisvalid, i.indisready,
           pg_get_indexdef(i.indexrelid) AS definition
    FROM target t JOIN pg_index i ON i.indrelid = t.oid JOIN pg_class c ON c.oid = i.indexrelid
), trigger_state AS (
    SELECT t.relname, g.tgname, g.tgenabled, pg_get_triggerdef(g.oid) AS definition
    FROM target t JOIN pg_trigger g ON g.tgrelid = t.oid WHERE NOT g.tgisinternal
), rule_state AS (
    SELECT t.relname, r.rulename, pg_get_ruledef(r.oid) AS definition
    FROM target t JOIN pg_rewrite r ON r.ev_class = t.oid
), database_state AS (
    SELECT datname, pg_get_userbyid(datdba) AS owner, datacl::text AS acl,
           has_database_privilege('gym_v2_test_runtime', oid, 'CONNECT') AS runtime_connect,
           has_database_privilege('gym_v2_test_owner', oid, 'CREATE') AS owner_create,
           pg_has_role('gym_v2_test_runtime', 'gym_v2_test_owner', 'MEMBER') AS test_owner_membership,
           pg_has_role('gym_v2_test_runtime', 'gym_v2_dev_owner', 'MEMBER') AS dev_owner_membership
    FROM pg_database WHERE datname = current_database()
)
SELECT
    (SELECT to_jsonb(r) FROM bronze.ingestion_runs r WHERE run_id = :'b09_run_id'::uuid) AS run_row,
    (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.page_id) FROM bronze.source_records r
     WHERE run_id = :'b09_run_id'::uuid) AS record_rows,
    jsonb_build_object(
        'schema', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.nspname) FROM schema_state x),
        'tables', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname) FROM table_state x),
        'columns', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname, x.attnum) FROM column_state x),
        'constraints', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname, x.conname) FROM constraint_state x),
        'indexes', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname, x.index_name) FROM index_state x),
        'triggers', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname, x.tgname) FROM trigger_state x),
        'rules', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.relname, x.rulename) FROM rule_state x),
        'database', (SELECT jsonb_agg(to_jsonb(x) ORDER BY x.datname) FROM database_state x)
    ) AS definition_state
\gset b09_before_
```

The statement runs in autocommit mode, so no open snapshot/transaction blocks setup. Do not proceed if capture fails or either synthetic row is missing. The quoted form `:'variable'` safely supplies a psql variable as a SQL literal.

#### 3. Repeat the existing setup with interactive administrator authentication

In a **separate verified PowerShell terminal**, locate `$repoRoot`, `$psql`, and `$setup` as above, then run only the test setup. Enter the administrator password at the prompt:

```powershell
& $psql -X -h localhost -p 5432 -U postgres -d gym_v2_test -W -v ON_ERROR_STOP=1 -f $setup
$LASTEXITCODE
```

Expected: exit code `0`. A failure is a failed B09 check, even if cleanup succeeds. Do not substitute noninteractive administrator authentication or grant runtime DELETE privileges.

#### 4. Compare every captured value

Return to the original runtime psql session. Without issuing another SQL query first, rerun the buffered snapshot with a different variable prefix, then compare all values:

```sql
\gset b09_after_
SELECT :'b09_before_run_row'::jsonb = :'b09_after_run_row'::jsonb AS run_unchanged,
       :'b09_before_record_rows'::jsonb = :'b09_after_record_rows'::jsonb AS records_unchanged,
       :'b09_before_definition_state'::jsonb = :'b09_after_definition_state'::jsonb AS definitions_unchanged;
```

Expected: all three results `true`, covering **every** run/source column, record count, payload, and captured definition/permission. Any `false`, missing variable/row, or error fails verification: stop and investigate, then perform targeted cleanup. If the session or query buffer was lost, comparison evidence was lost; clean up and repeat with a fresh UUID rather than claiming success.

#### 5. Cleanup and interruption recovery

Open a separate administrator session with an interactive prompt:

```powershell
& $psql -X -h localhost -p 5432 -U postgres -d gym_v2_test -W -v ON_ERROR_STOP=1
```

Substitute **only the generated synthetic UUID printed in step 1**, never an existing run ID. The same commands are the recovery procedure after an interrupted or uncertain fixture commit; if the runtime session still has an open transaction, roll it back or close it first.

```sql
\set ON_ERROR_STOP on
\set b09_run_id '<generated-synthetic-run-uuid>'
BEGIN;
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres' OR current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Unsafe synthetic-cleanup target.';
    END IF;
END;
$guard$;
SET LOCAL ROLE gym_v2_test_owner;
DELETE FROM bronze.source_records WHERE run_id = :'b09_run_id'::uuid;
DELETE FROM bronze.ingestion_runs WHERE run_id = :'b09_run_id'::uuid;
COMMIT;
```

After the cleanup commit, use the runtime session (or reopen it with `-w`) for a **separate read-only transaction**. Retain/set the same generated `b09_run_id` variable:

```sql
BEGIN READ ONLY;
SELECT current_database(), session_user, current_user;
SELECT (SELECT count(*) FROM bronze.ingestion_runs WHERE run_id = :'b09_run_id'::uuid) AS runs,
       (SELECT count(*) FROM bronze.source_records WHERE run_id = :'b09_run_id'::uuid) AS records;
COMMIT;
```

Expected: identity `gym_v2_test / gym_v2_test_runtime / gym_v2_test_runtime`, then counts `0, 0`. A nonzero count or failed cleanup needs owner investigation scoped to that UUID. Never clear all runs or weaken permissions. Record each reproduction's actual rerun, comparison, and cleanup results separately from these expected results. The Lead Engineer's completed check and successful cleanup are recorded above; the implementation agent did not execute administrator checks or commit fixtures.

## Troubleshooting and limits

- Missing Psycopg: install the pinned dependency into the selected virtual environment, not global Python. Missing psql/PATH: use the reviewed PostgreSQL 18 executable described in the Windows guide.
- Connection failure: confirm service readiness, explicit environment, password-file path/ACLs, exact `localhost` entries, and absence of other PG overrides locally. The safe error deliberately does not distinguish a bad password, unavailable server, or rejected identity.
- B02 fails without a specific invalid-password rejection: investigate the control connection, local authentication rules, and server availability; another operational failure is not passing evidence. See [PostgreSQL SQLSTATE codes](https://www.postgresql.org/docs/18/errcodes-appendix.html).
- B03 fails with authentication rather than CONNECT: correct the local negative-test entries; do not grant cross-environment access. B09 uses an interactive administrator password prompt and requires keeping its runtime snapshot session open.
- Setup rejects a definition, owner, membership, or ACL: stop and review the discrepancy. Do not DROP/TRUNCATE, bypass checks, or grant broad privileges to make it pass. Lock timeouts require finishing conflicting work before retrying.
- JSON-object, uniqueness, time-order, or FK failures abort the current transaction. Roll back before further SQL; never accept a partially persisted run.

The Lead Engineer completed PostgreSQL setup, connectivity, integration tests, independent test-schema inspection, and manual B09 verification as recorded above. For Issue #18, the Lead Engineer also verified legacy migration and preservation, repeat migration, test and development column definitions, runtime ownership and privileges, and the development upgrade. Fresh schema creation and deliberate schema drift rejection were not run and were deferred with Lead Engineer approval; a complete independent before-and-after catalog comparison was not performed. See the [Issue #18 evidence](bronze-ingestion.md) for the test results and additional verification. Those database operations remain **unexecuted by the implementation agent**. The dev/test databases still share one instance; cluster-wide access isolation is not established here.

The Lead Engineer reported an authorized live ingestion and reconciliation of the manifest and database counts for all three sources; this confirms internal extraction and persistence counts, not an atomic Notion snapshot. At the Issue #18 evidence update, backups had been created but restoration had not been tested, Silver, Gold, a Power BI report, and scheduling were not yet implemented, end-to-end pipeline execution had not been verified, and all 33 broader pipeline acceptance cases were **Not run**. Durable recovery after process termination is unimplemented, and second-machine reproduction remains untested. See the [current verification record](manual-pipeline-validation.md) for later restoration and pipeline evidence and its limitations.
