# Notion-to-PostgreSQL Bronze ingestion

Issue #18 connects the existing read-only Notion extractor to the local Bronze database. It keeps complete extracted observations and their source lineage; it does not clean measurements, resolve relations, implement Silver or Gold, or publish a dashboard. Issue #16's historical verification is recorded in the [Bronze database guide](bronze-database.md). At Issue #18 verification, all 33 broader [pipeline acceptance cases](definition-of-done.md) were **Not run**; see the [current verification record](manual-pipeline-validation.md) for later evidence.

## Flow and data contract

The loader checks an explicit environment and the existing [Notion configuration](../config/notion-schema.example.json), creates one run UUID and an aware start time, completes extraction, and captures the completion time. It validates the entire extraction before opening a database connection. It then persists one run and all source observations in a single transaction. No module import contacts Notion or PostgreSQL. Read the [extractor contract](notion-workout-extraction.md) and [schema-verification guide](notion-schema-verification.md) for the upstream scope and limitations.

The three source envelopes each supply database and data-source identities and a record list, including an empty list when there are no records. The run's `source_manifest` records each source's database ID, data-source ID, and count. One `bronze.source_records` row represents one page observation in one run; `payload` holds the complete extracted record, while typed columns hold the page, source, parent lineage, and timestamps. Separate logical runs retain separate observations, even for unchanged pages.

Validation checks source sets and identities against configuration, UUID equivalence, parent lineage, aware timestamps, globally duplicate page IDs, JSON-compatible payloads, and consistency of prepared columns with their source envelope and record. Set 3, nulls, incomplete pairs, checkbox values, unresolved relations, mapped properties, rich text, and supplied archive/trash flags are retained. A rejected extraction produces no database writes. Later measurement or relationship rules are outside this loader.

## Schema setup and upgrade

The Lead Engineer independently verified the legacy migration and upgraded the development schema; the implementation agent did not execute the setup or upgrade. See [recorded verification](#recorded-issue-18-verification) for the results and remaining gaps. Review [001_bronze_schema.sql](../sql/001_bronze_schema.sql), [002_bronze_permissions.sql](../sql/002_bronze_permissions.sql), the loader, and tests before running anything. The existing transactional 002 entry point handles fresh setup and the non-destructive upgrade from the exact Issue #16 schema. It adds nullable `source_manifest jsonb`, retaining every legacy row and value. Legacy NULL manifests cannot establish an identical replay. The loader supplies a complete manifest for each new run; no legacy record is silently backfilled. Ownership, constraints, grants, and isolation must continue to satisfy the strict setup checks. Unexpected schema drift is an error for owner review.

On the verified V2 checkout, follow the prerequisite checks and interactive administrator procedure in [Bronze database setup](bronze-database.md#owner-executed-schema-setup). The same `002_bronze_permissions.sql` command applies to each environment. Use `psql -W` and enter the administrator password interactively; do not place it in a password file, environment variable, command argument, or repository file. Take appropriate backups before an owner-authorized change.

For independent upgrade verification in an isolated synthetic environment, separately verify fresh creation, an exact Issue #16 upgrade with a retained legacy row, a second compatible setup, and rejection of deliberately unexpected schema drift without partial changes. Compare pre/post legacy rows, definitions, owner, constraints, and runtime privileges; check that the legacy manifest is NULL. The Issue #16 manual B09 repeatability snapshot must start **after** this upgrade. This is a proposed procedure; the specific checks the Lead Engineer actually completed are recorded below. Fresh creation and deliberate drift rejection remain **Not run**, deferred with Lead Engineer approval.

Use only a separately approved synthetic installation with the Issue #14 prerequisites and the expected `gym_v2_test` name; do not recreate or damage the existing databases to simulate a fresh setup. Start the legacy-upgrade case from the reviewed Issue #16 definitions and a generated, inventoried synthetic run ID. To compare every old run-column value without selecting any other run, hold a verified test-runtime psql session open and capture this query **before** the upgrade:

```sql
\set legacy_run_id '<inventoried-synthetic-legacy-run-uuid>'
SELECT to_jsonb(r) - 'source_manifest' AS old_columns
FROM bronze.ingestion_runs r WHERE run_id = :'legacy_run_id'::uuid
\gset legacy_before_
```

After the owner runs the reviewed 002 entry point in a separate interactive administrator session, return to the unchanged runtime session and run:

```sql
\gset legacy_after_
SELECT :'legacy_before_old_columns'::jsonb = :'legacy_after_old_columns'::jsonb AS old_values_unchanged;
SELECT source_manifest IS NULL AS legacy_manifest_is_null
FROM bronze.ingestion_runs WHERE run_id = :'legacy_run_id'::uuid;
```

Both results must be true; separately snapshot and compare any synthetic child rows and the approved definitions and grants. Follow the [B09 snapshot procedure](bronze-database.md#2-capture-complete-rows-and-schema-state-in-runtime-session-memory) for scoped row and catalog checks, allowing only the approved added column across the upgrade. Re-run 002 and confirm an unchanged post-upgrade snapshot. For a drift-rejection case, use only a disposable synthetic installation; capture its state before and after the rejected setup and verify that no partial change committed. Clean up only inventoried synthetic run IDs using the scoped procedure below. If any snapshot or setup fails, stop and investigate rather than recording a pass.

## Atomicity, retries, and replay

A logical run retains its UUID, extraction timestamps, manifest, and prepared observations across persistence attempts; retries do not re-query Notion. At most three persistence attempts are allowed for explicitly classified transient failures, with bounded delays. Validation, authorization, integrity, and content-conflict failures are not transient retries. PostgreSQL lock and statement waits are bounded.

The run's unique primary key arbitrates concurrent attempts. If a run already exists, the loader verifies timestamps, complete manifest, observation count, identities, typed metadata, and full payloads independent of observation order. PostgreSQL JSONB comparison supplies JSONB equality semantics for payload and manifest. A matching replay succeeds without inserting, updating, or deleting records; missing, extra, conflicting, or legacy-unverifiable contents fail. No repair appends records to an existing run.

If commit confirmation is lost, the connection is discarded and the loader reconnects to inspect the same run. An identical complete persisted run is verified success. If it is absent, a bounded retry still claims the same unique key: an absent read alone does not prove the earlier transaction has finished resolving. Conflicting or incomplete contents fail, and inability to verify leaves an unresolved outcome. Recovery is limited to the same process while the prepared extraction remains in memory; durable recovery after termination is not implemented.

### Investigating an unresolved commit

On an unresolved CLI outcome, retain the reported application-generated run UUID locally along with the invocation's start and end times. This UUID identifies the logical ingestion run; it is not a Notion source or page ID. Do not share private source identifiers, records, credentials, or logs.

Open a separate runtime connection to the intended database and start a read-only transaction. For the CLI's development environment, confirm `gym_v2_dev` and `gym_v2_dev_runtime` as described in the database guide. Replace the placeholder with the reported run UUID:

```sql
BEGIN READ ONLY;
SELECT current_database(), session_user, current_user;
-- Proceed only for gym_v2_dev / gym_v2_dev_runtime / gym_v2_dev_runtime.
\set affected_run_id '<locally-retained-run-uuid>'
SELECT r.run_id, r.started_at, r.extraction_completed_at, r.recorded_at,
       count(s.run_id) AS observation_count
FROM bronze.ingestion_runs AS r
LEFT JOIN bronze.source_records AS s ON s.run_id = r.run_id
WHERE r.run_id = :'affected_run_id'::uuid
GROUP BY r.run_id, r.started_at, r.extraction_completed_at, r.recorded_at;
COMMIT;
```

A visible row establishes that this run's shown state is persisted; it does not establish that every extracted value matches. A missing row in one snapshot does not prove that an in-flight transaction cannot later commit. Exact replay verification requires the original prepared extraction, its UUID, timestamps, complete manifest, and all observations. Those are retained only in process memory: if lost, the current CLI cannot establish exact replay equivalence from the database or reconstruct the original extraction. Treat the outcome as unresolved, do not report a verified replay, and do not blindly restart ingestion. Seek an engineering decision after investigating; no durable recovery mechanism is provided.

For older invocations where no run UUID was reported or retained, an owner may instead search a narrow UTC window covering the invocation. In a separate read-only runtime transaction, confirm the same database and role identity before running:

```sql
\set window_start '<invocation-start-UTC>'
\set window_end '<invocation-end-UTC>'
SELECT r.run_id, r.started_at, r.extraction_completed_at, r.recorded_at,
       count(s.run_id) AS observation_count
FROM bronze.ingestion_runs AS r
LEFT JOIN bronze.source_records AS s ON s.run_id = r.run_id
WHERE r.started_at >= :'window_start'::timestamptz
  AND r.started_at <= :'window_end'::timestamptz
GROUP BY r.run_id, r.started_at, r.extraction_completed_at, r.recorded_at
ORDER BY r.started_at;
```

Keep candidates and timing details local. Time correlation alone cannot prove a candidate belongs to the invocation. If there are multiple plausible candidates, no candidate, an uncertain time window, or insufficient independent evidence, stop and investigate without guessing. Even an independently supported candidate does not establish exact replay equivalence.

## Run with separately approved live access

The CLI requires an explicit configuration, environment, and `--allow-live-extraction`. This flag is a technical safeguard and does not replace the Lead Engineer's separate live-extraction approval. Real workout data is permitted only in the development database; `gym_v2_test` is reserved for synthetic verification. Use the existing protected credential setup from the [database guide](bronze-database.md#dependencies-and-runtime-connection) and securely supply `NOTION_TOKEN` as described in the [schema guide](notion-schema-verification.md#configuration-and-credentials). Do not expose credentials, private configuration, raw records, or debug logs.

From the verified V2 repository root, after the upgrade and separate authorization:

```text
.venv/Scripts/python.exe -B -m scripts.ingest_bronze --environment dev --config <private-config-path> --allow-live-extraction
```

Substitute a local private configuration path without publishing it. A successful report contains safe status and counts, not page IDs, measurements, or source payloads. Failures use a nonzero exit status. An unresolved commit outcome requires owner investigation; do not blindly rerun an extraction and assume it is the same logical run.

## Synthetic verification

Run offline tests without PostgreSQL opt-in and without real credentials:

```powershell
$env:GYM_V2_RUN_POSTGRES_TESTS = '0'
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests') -q
```

The Lead Engineer's independent offline execution reported **826 passed, 53 skipped in 3.19 seconds**. Offline results do not verify database setup or real-driver behavior. The database integration and full-suite results are recorded separately below.

The new synthetic database integration tests are **owner-only** and require the isolated `gym_v2_test` database, approved test runtime credentials, the reviewed upgraded schema, and `GYM_V2_RUN_POSTGRES_TESTS=1`. They generate synthetic run IDs and require an explicit, absolute `GYM_V2_TEST_RUN_INVENTORY` path inside the system temporary directory. Create a fresh inventory file for each verification campaign; do not reuse a previous campaign's inventory. Each ID is appended, flushed, and synced before its fixture can reach the database. Keep that inventory and its path even if a test fails or is interrupted, until cleanup is independently verified. Do not point it at a private or existing important file.

```powershell
$tempDirectory = & $python -B -c 'import tempfile; print(tempfile.gettempdir())'
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $tempDirectory -PathType Container)) { throw 'Cannot locate the Python temporary directory.' }
$inventoryPath = Join-Path $tempDirectory ("gym-v2-synthetic-" + [guid]::NewGuid().ToString() + '.txt')
$inventoryFile = [IO.File]::Open($inventoryPath, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
$inventoryFile.Dispose()
$env:GYM_V2_TEST_RUN_INVENTORY = $inventoryPath
$env:GYM_V2_RUN_POSTGRES_TESTS = '1'
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests\test_ingest_bronze_integration.py') -s -q
Remove-Item Env:GYM_V2_RUN_POSTGRES_TESTS, Env:GYM_V2_TEST_RUN_INVENTORY
```

Review the synthetic-only inventory locally and retain it until cleanup has been independently verified. For a separate full-suite campaign with PostgreSQL opt-in, create another fresh inventory using the same setup and select the `tests` directory instead of the single integration module. Never place administrator credentials in these tests or grant DELETE to the runtime role.

### Owner cleanup and interrupted-test recovery

Stop all test processes before reading the retained inventory from this synthetic test execution, so no further IDs can be appended during cleanup. If restarting the shell, set `$inventoryPath` to the retained path for that same campaign; do not create a replacement inventory. Confirm every entry was generated for the approved isolated test, and that the file contains no unrelated IDs. The following PowerShell loads one snapshot of the inventory into memory and requires nonempty, distinct, canonical version-4 UUIDs, matching the test fixture's generated format. It does not open the database or print credentials. Use the same snapshot for cleanup and independent verification; if interrupted, retain the inventory, close or roll back any open transaction, revalidate it, and repeat the scoped procedure.

```powershell
# Use the retained $inventoryPath from this campaign, including after an interruption.
$syntheticIds = @(Get-Content -LiteralPath $inventoryPath)
$uuidPattern = '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$'
if ($syntheticIds.Count -eq 0 -or
    @($syntheticIds | Where-Object { $_ -notmatch $uuidPattern }).Count -ne 0 -or
    @($syntheticIds | Sort-Object -Unique).Count -ne $syntheticIds.Count) {
    throw 'The synthetic inventory is empty, malformed, or contains duplicates.'
}
$syntheticCsv = $syntheticIds -join ','
$psqlCommand = Get-Command psql.exe -ErrorAction SilentlyContinue
if ($null -ne $psqlCommand) {
    $psql = $psqlCommand.Source
} else {
    $psql = '<absolute-path-to-postgresql-bin>\psql.exe' # Set locally to the installed client.
}
if (-not (Test-Path -LiteralPath $psql -PathType Leaf)) { throw 'Set $psql to the installed client.' }
& $psql -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 -v "synthetic_ids=$syntheticCsv"
```

Enter the administrator password interactively; never put it in `PGPASSFILE`, an environment variable, a command argument, or a repository file. In this session, execute the single guarded cleanup transaction below. It validates the UUID list again in PostgreSQL, limits both deletes to that list, and removes children before parents. The database and administrator identity guard runs before deletion.

```sql
\set ON_ERROR_STOP on
BEGIN;
SELECT set_config('gym_v2.synthetic_ids', :'synthetic_ids', true) IS NOT NULL AS inventory_loaded;
DO $guard$
DECLARE
    ids text[] := string_to_array(current_setting('gym_v2.synthetic_ids'), ',');
    item text;
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres' OR current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Unsafe synthetic-cleanup target.';
    END IF;
    IF ids IS NULL OR cardinality(ids) = 0 OR
       cardinality(ids) <> (SELECT count(DISTINCT lower(value)) FROM unnest(ids) AS t(value)) THEN
        RAISE EXCEPTION 'Invalid synthetic inventory.';
    END IF;
    FOREACH item IN ARRAY ids LOOP
        IF item IS NULL OR item !~* '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
            RAISE EXCEPTION 'Invalid synthetic inventory.';
        END IF;
    END LOOP;
END;
$guard$;
SET LOCAL ROLE gym_v2_test_owner;
DELETE FROM bronze.source_records
WHERE run_id = ANY(string_to_array(current_setting('gym_v2.synthetic_ids'), ',')::uuid[]);
DELETE FROM bronze.ingestion_runs
WHERE run_id = ANY(string_to_array(current_setting('gym_v2.synthetic_ids'), ',')::uuid[]);
COMMIT;
```

After a successful commit, open a **separate** test-runtime connection with the same PowerShell inventory snapshot and the protected runtime password-file setup:

```powershell
& $psql -X -w -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_test -v ON_ERROR_STOP=1 -v "synthetic_ids=$syntheticCsv"
```

Verify in a new read-only transaction. The identity guard prevents verification against the wrong database or role.

```sql
\set ON_ERROR_STOP on
BEGIN READ ONLY;
SELECT set_config('gym_v2.synthetic_ids', :'synthetic_ids', true) IS NOT NULL AS inventory_loaded;
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'gym_v2_test_runtime' OR current_user <> 'gym_v2_test_runtime' THEN
        RAISE EXCEPTION 'Unsafe synthetic-verification target.';
    END IF;
END;
$guard$;
SELECT (SELECT count(*) FROM bronze.ingestion_runs
        WHERE run_id = ANY(string_to_array(current_setting('gym_v2.synthetic_ids'), ',')::uuid[])) AS runs,
       (SELECT count(*) FROM bronze.source_records
        WHERE run_id = ANY(string_to_array(current_setting('gym_v2.synthetic_ids'), ',')::uuid[])) AS records;
COMMIT;
```

Both counts must be zero. Stop on any validation, connection, cleanup, or verification failure and retain the inventory for recovery. Never truncate, delete unrelated records, or weaken runtime permissions. Record actual results separately from these expected results.

For Git Bash, locate the PostgreSQL client on `PATH` or set its installed path locally. Quote the variable when using it in place of `psql` in the reviewed commands; an example placeholder is not an executable path.

```bash
if command -v psql.exe >/dev/null 2>&1; then
  psql_command="$(command -v psql.exe)"
elif command -v psql >/dev/null 2>&1; then
  psql_command="$(command -v psql)"
else
  psql_command='/path/to/PostgreSQL/bin/psql.exe' # Replace locally.
fi
if [ ! -x "$psql_command" ]; then
  printf '%s\n' 'Set psql_command to the installed PostgreSQL client.' >&2
else
  "$psql_command" --version
fi
```

## Recorded Issue #18 verification

The following results were reported by the Lead Engineer as independently executed; the procedures above describe how to reproduce checks and do not themselves establish results.

- Offline suite: **826 passed, 53 skipped in 3.19 seconds**. New PostgreSQL integration suite: **19 passed in 6.14 seconds**. Full regression suite: **879 passed in 12.09 seconds**.
- Legacy schema migration passed, preserving the legacy run and observations with the legacy manifest still NULL. Repeated migration and data preservation passed. Test and development column definitions, runtime ownership and SELECT/INSERT permissions, and runtime UPDATE/DELETE restrictions passed verification.
- The synthetic inventory contained **115 unique valid UUIDs**. Scoped synthetic cleanup passed, and independent runtime verification found zero remaining runs and observations from that inventory.
- Development schema upgrade passed. Authorized live ingestion passed on its first persistence attempt; live manifest and database counts reconciled for all three sources. This reconciliation confirms internal extraction and persistence counts, not an atomic Notion snapshot.
- Pre-migration and post-ingestion backups were successfully created. The post-ingestion backup was verified as nonempty and excluded from Git. Restoration was not tested during Issue #18 verification; see the [current verification record](manual-pipeline-validation.md) for later restoration evidence and its limits.

Fresh schema creation and deliberate schema drift rejection remained **Not run** at Issue #18 verification, deferred with Lead Engineer approval. A complete independent before-and-after catalog comparison was not performed. Backup restoration, second-machine reproduction, and all 33 broader pipeline acceptance cases were untested at that time. Durable recovery after process termination remains unimplemented, and second-machine reproduction remains unverified. See the [current verification record](manual-pipeline-validation.md) for subsequent results and remaining limits.

## Troubleshooting and limits

- Configuration or extraction failure: check source mappings and access locally without printing values. No partial extraction should be loaded.
- Database failure: confirm the upgraded schema, explicit environment, service readiness, protected runtime password-file configuration, and role permissions. Safe errors deliberately suppress driver details. Do not grant broader privileges to make a test pass.
- Replay mismatch or missing manifest: stop and investigate locally; never append a repair to an existing run. A new logical extraction requires a new run UUID.
- Inventory or cleanup failure: stop owner verification and retain generated IDs for narrowly scoped recovery. Do not treat an interrupted test as cleaned up until a separate transaction confirms zero rows.
- Extractor pagination is not an atomic Notion snapshot and cannot prove no concurrent changes or deletions. This issue did not provide deletion reconciliation, durable in-flight recovery, backup-restoration proof, second-machine reproduction, Silver/Gold logic, a dashboard, or scheduling. See the [current verification record](manual-pipeline-validation.md) for subsequent evidence and remaining limits.

The implementation agent did not execute live Notion extraction, real PostgreSQL integration tests, or schema setup/upgrade. The separate Lead Engineer results are recorded above; passing offline mocks alone does not establish live database behavior.
