# Silver validation and measurement history

Issue #20 defines a PostgreSQL transformation of committed Bronze observations. It does not contact Notion, perform Gold calculations, publish a dashboard, or schedule work. At Issue #20 verification, all 33 broader [pipeline acceptance cases](definition-of-done.md) were **Not run**; see the [current verification record](manual-pipeline-validation.md) for later evidence. The procedures below are reproducible owner instructions; separately reported Lead Engineer execution evidence appears in [Verification evidence](#verification-evidence).

## Tables and lineage

| Table | Grain and purpose |
| --- | --- |
| `silver.exercises` | One exercise page; its current name, supplied availability flags and last observed run. |
| `silver.workout_sessions` | One Workout Log page; current name, mapped reporting time, availability and last observed run. |
| `silver.exercise_entries` | One entry page; latest observed state and eligibility, with separately retained accepted associations. |
| `silver.measurement_versions` | One accepted chronological measurement version per entry; a composite foreign key identifies the originating Bronze observation. |
| `silver.relationship_history` | One observed association state per entry and Bronze run, including target IDs and validation statuses. |
| `silver.validation_issues` | One run, source, retained page identity and reason; missing-record issues reference the detecting run without requiring an absent observation. |
| `silver.processed_runs` | One successfully transformed Bronze run, recorded atomically with its Silver changes. |

Stable page IDs are UUIDs. Foreign keys preserve run, observation and entity lineage. Versions use positive BIGINT sequence numbers; weights, repetitions and treadmill distances use NUMERIC, with nonnegative weights/distances and positive whole-number repetitions. Null and incomplete sets are retained. Run and entry uniqueness constraints prevent duplicate historical rows. Names and relationship statuses use text, times use timezone-aware timestamps, and the Completed field is Boolean. The definitions and exact constraints are in [003_silver_schema.sql](../sql/003_silver_schema.sql).

## Rules

An accepted measurement version requires all seven mapped weight, repetition and treadmill fields to be valid and each relationship to resolve to exactly one available target. Valid numbers paired with invalid relationships cannot become accepted measurements: otherwise, a later relationship correction could associate those numbers with the wrong exercise or session. Rejected observations remain in Bronze, while their relationship observations and validation issues remain traceable in Silver.

Each eligible measurement is compared with the latest accepted version using null-safe comparisons. Null transitions and returns to earlier values create chronological versions; numerically equal values do not. Invalid observations never partly replace a prior accepted version. A new entry with invalid numbers or relationships has no accepted measurement. Checkbox, names, relationships, timestamps and availability changes alone do not create measurement versions. Only complete weight/repetition pairs in Sets 1 and 2 may later qualify for progression; Silver preserves Set 3 and treadmill values without calculating Gold results.

Entry relationships are resolved by stable page ID, not name or date. Missing, multiple, unresolved and unavailable targets are flagged. The latest observation and the last accepted association are distinct: invalid relations exclude reporting; an invalid measurement retains the prior accepted measurement and associations, and reporting eligibility requires both observed associations to match those accepted associations. A corrected association with invalid measurements remains excluded until a valid observation accepts it; repeating the invalid observation does not accept the new association. A valid association correction can change the accepted association without creating an unchanged measurement version. Relationship history is independent of measurement history, and renamed or newly seen exercises retain their stable identity. If a valid rich-text title has no renderable text, the Silver name remains NULL and an issue is recorded; the original title remains in Bronze.

Dimensions are loaded before entries. Missing means absent from the latest complete extraction, not proven deletion. Supplied archived, is-archived and trash flags are retained without inventing source flags. Missing or unavailable entities and their dependent entries are excluded; reappearance triggers reevaluation. No history is physically deleted. A complete empty extraction can mark every previously seen record missing.

The mapped entry and Workout Log `created_time` properties supply Silver reporting timestamps, separately from mandatory Bronze source metadata. A supplied mapped timestamp must be a valid, finite ISO-style date and clock time with an explicit UTC designator or numeric timezone offset. Supported fractional seconds and equivalent timezone-aware instants are preserved. A missing or explicit JSON null mapped timestamp remains NULL and is flagged; no extraction or source metadata timestamp replaces it, and its absence alone does not exclude an otherwise valid entry from reporting. The present extractor and Bronze loader reject missing mapped timestamps, so synthetic Bronze fixtures exercise downstream compatibility only; this does not establish end-to-end D1/D2 acceptance. Philippine reporting weeks are outside this issue.

## Ordering, transactions, and safety

Runs are ordered by `(extraction_completed_at, started_at, run_id)`. Complete three-source manifests, identities and counts must agree with Bronze. Each observation's typed page identity, parent data-source identity, source creation time and last-edited time must agree with its top-level payload metadata; UUIDs and timestamp instants are compared by value after validation, not by their text representation. This mandatory source metadata is distinct from nullable mapped reporting timestamps. Null legacy manifests, inconsistent source identities or payload lineage, late-arriving older runs, or extra/missing observations stop processing before later history. Previously processed runs are audited again even when there is no new run. The processor uses a transaction-scoped advisory lock, a repeatable-read snapshot, bounded waits, and a separate transaction per run; the processed marker commits with the changes. Failure stops later runs. An uncertain commit is reported for owner investigation; do not blindly rerun it as a recovery procedure.

Bronze's existing runtime privileges allow later observation inserts. A consistent snapshot cannot see an insert committed after that snapshot; the next Silver audit must detect a resulting count mismatch. This does not establish an atomic Notion snapshot. The owner must investigate any integrity failure, rather than alter history to make it pass. Bronze is never modified by the transformation.

The environment-specific non-login owner owns Silver. The runtime role receives SELECT/INSERT/UPDATE only on the three current-state tables and SELECT/INSERT on the four history/marker tables. Runtime DELETE, TRUNCATE, schema CREATE and owner-role membership are not granted. History is not database-enforced immutable: runtime INSERT privileges allow arbitrary new historical rows within database constraints. Setup is administrator-run, transactional and non-destructive; incompatible definitions or grants require review rather than silent adoption. Existing Bronze permissions remain unchanged.

## Proposed owner setup and run

Review the SQL, Python, role prerequisites and [Bronze setup guide](bronze-database.md#owner-executed-schema-setup). From the verified V2 checkout, locate the installed PostgreSQL 18 `psql.exe` even if it is not on PATH, then run [004_silver_permissions.sql](../sql/004_silver_permissions.sql) against the authorized environment with the administrator password entered interactively. Do not put that password in environment variables, command arguments, or a password file. For example, in PowerShell after setting `$repoRoot` to the verified repository root and `$psql` to the locally installed executable:

```powershell
$setup = Join-Path $repoRoot 'sql\004_silver_permissions.sql'
& $psql -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 -f $setup
$LASTEXITCODE
```

Repeat against `gym_v2_dev` only after separate approval and appropriate backups. An expected exit code of zero is not a substitute for independently inspecting definitions and permissions. Stop on a setup or drift-check failure.

### Proposed independent setup and drift verification

These instructions are procedures, distinct from the Lead Engineer's execution evidence below. Obtain separate authorization for the dedicated, isolated `gym_v2_test` environment and, separately, for each deliberate drift probe. Confirm the test database, loopback endpoint, administrator identity, current definitions, synthetic inventory, and a usable recovery plan before beginning. Stop all other test writers. Do not run the drift probes on development or any database containing private data. If the owner cannot establish those conditions or recover safely, defer the probes rather than weaken the setup guards.

1. Independently confirm that Silver is absent before testing fresh setup; do not remove an existing schema to manufacture this condition. Run the setup command above and inspect its result. A preexisting schema means fresh creation remains unverified unless the owner separately arranges an approved clean test environment.
2. In a separate read-only session inspect all seven tables' columns, types, defaults, constraints and indexes using `\d+ silver.<table>` and PostgreSQL catalogs. Check schema and table ownership, direct ACLs (including PUBLIC), role memberships, and effective runtime privileges. Expected: SELECT and INSERT on all seven; UPDATE only on `exercises`, `workout_sessions`, and `exercise_entries`; no DELETE, TRUNCATE, schema CREATE, owner membership, or extra PUBLIC grants. Check that Bronze UPDATE and DELETE remain denied. Compare actual definitions and privileges with the reviewed SQL, not just a successful exit code.
3. Run the separately opted-in synthetic campaign below. With the campaign stopped, retain its inventory and record a private local baseline of the complete synthetic rows in all nine Bronze and Silver tables, plus their definitions and ACLs. Repeat the same administrator setup command and require exit code zero. Independently compare complete rows, definitions, ownership and effective permissions against the baseline; retain the inventory for scoped cleanup. Counts alone do not establish preservation.
4. For the separately approved schema drift probe, first verify the exact test database and administrator identity and record the baseline. Confirm that `silver.processed_runs.processed_at` has its original `CURRENT_TIMESTAMP` default. In an interactive administrator connection opened with `-X -W -v ON_ERROR_STOP=1`, use the guarded transaction below to change only that default to `statement_timestamp()`. Rerun the setup command in a separate administrator process; it must reject the incompatible definition with psql exit code 3 and its transaction rolls back on disconnect. If setup succeeds or fails for a different reason, stop and investigate. After independently confirming that the temporary default is the only deviation, run the guarded restoration transaction below. On any mismatch, stop instead of attempting a repair. Rerun setup, require success, and independently compare normalized database snapshots with the baseline. Do not drop or recreate the schema.
5. After confirming restoration, test permission drift separately: as the Silver owner in an administrator session, grant the test runtime role DELETE on `silver.exercises`, then reset the role. Rerun setup in a separate process; it must reject the unauthorized grant with psql exit code 3 and its transaction roll back on disconnect. If it succeeds or fails for a different reason, stop and investigate. After independently confirming the added grant is the only deviation, restore the baseline by revoking precisely that grant as the same owner, then independently inspect direct and effective privileges, including PUBLIC and membership. On any mismatch, stop instead of attempting a repair. Do not proceed if baseline permissions were already incompatible or if any additional drift is found.
6. After each probe, rerun the reviewed setup only after restoring the baseline, require success, and independently compare the full synthetic rows, definitions and ACLs again. If any command, identity check, or comparison fails, stop, preserve the inventory and evidence, and investigate before cleanup. Use the inventory-based cleanup below only after final verification. Never run administrator authentication inside pytest.

For step 4, use these separate transactions, checking the expected expression and identity before each alteration. Stop if either guard fails; the failed transaction must be rolled back or the connection closed.

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR (SELECT pg_get_expr(d.adbin, d.adrelid)
           FROM pg_catalog.pg_attrdef d
           JOIN pg_catalog.pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
           WHERE d.adrelid = 'silver.processed_runs'::regclass AND a.attname = 'processed_at')
          IS DISTINCT FROM 'CURRENT_TIMESTAMP' THEN
        RAISE EXCEPTION 'Schema probe identity or original default guard failed.';
    END IF;
END;
$guard$;
ALTER TABLE silver.processed_runs ALTER COLUMN processed_at SET DEFAULT statement_timestamp();
COMMIT;
```

After the setup rejection and independent confirmation that this default is the only deviation, restore it:

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $guard$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR (SELECT pg_get_expr(d.adbin, d.adrelid)
           FROM pg_catalog.pg_attrdef d
           JOIN pg_catalog.pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
           WHERE d.adrelid = 'silver.processed_runs'::regclass AND a.attname = 'processed_at')
          IS DISTINCT FROM 'statement_timestamp()' THEN
        RAISE EXCEPTION 'Schema restoration identity or temporary default guard failed.';
    END IF;
END;
$guard$;
ALTER TABLE silver.processed_runs ALTER COLUMN processed_at SET DEFAULT CURRENT_TIMESTAMP;
COMMIT;
```

For catalog inspection, the owner can use `pg_catalog.pg_constraint` with `pg_get_constraintdef`, `pg_catalog.pg_indexes`, `information_schema.columns`, `pg_catalog.pg_namespace`, `pg_catalog.pg_class`, `aclexplode`, `pg_has_role`, `has_schema_privilege`, and `has_table_privilege`. Record normalized results locally without publishing identifiers or row values. To compare definitions, the administrator creates a transaction-local reference schema assigned to the Silver owner, without temporarily granting that owner database CREATE. The reference schema must not remain after either success or a rolled-back failure. Check this explicitly without attempting to remove an unexpected object.

Use the protected runtime connection described in the [Bronze guide](bronze-database.md#dependencies-and-runtime-connection). Following separate Lead Engineer approval for development data:

```text
.venv/Scripts/python.exe -B -m scripts.transform_silver --environment dev --allow-live-processing
```

The flag is an additional safeguard, not authorization by itself. Use `--environment test` for a separately approved synthetic test database. Safe messages omit identifiers and driver details. Never publish private source values, credentials, or database output.

## Proposed synthetic verification and cleanup

Run the normal offline regression suite first with database opt-in disabled. Existing Bronze integration tests can leave committed fixtures; finish and independently verify their [scoped cleanup](bronze-ingestion.md#owner-cleanup-and-interrupted-test-recovery) before the dedicated Silver campaign. Do not run the Silver integration module in parallel with other tests or writers. It requires a verified, empty synthetic `gym_v2_test` Bronze and Silver state and a new inventory file in Python's temporary directory. It verifies test database and runtime identities before writes. The extra Silver opt-in keeps the normal PostgreSQL regression campaign separate.

The following PowerShell is a proposed sequence from the verified checkout, with `$python` set to the repository virtual-environment executable and protected test runtime authentication configured:

```powershell
$env:GYM_V2_RUN_POSTGRES_TESTS = '0'
$env:GYM_V2_RUN_SILVER_TESTS = '0'
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests') -q

$tempDirectory = & $python -B -c 'import tempfile; print(tempfile.gettempdir())'
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $tempDirectory -PathType Container)) { throw 'Cannot locate the Python temporary directory.' }
$inventoryPath = Join-Path $tempDirectory ('gym-v2-silver-' + [guid]::NewGuid().ToString() + '.jsonl')
$env:GYM_V2_SILVER_TEST_INVENTORY = $inventoryPath
$env:GYM_V2_RUN_POSTGRES_TESTS = '1'
$env:GYM_V2_RUN_SILVER_TESTS = '1'
& $python -B -m pytest -p no:cacheprovider (Join-Path $repoRoot 'tests\test_silver_integration.py') -q
Remove-Item Env:GYM_V2_RUN_POSTGRES_TESTS, Env:GYM_V2_RUN_SILVER_TESTS, Env:GYM_V2_SILVER_TEST_INVENTORY
```

The fixture exclusively creates that new file and appends each attempted synthetic run, corresponding synthetic page IDs, and observed relation targets as JSON lines, flushing and syncing before database writes. Retain the path and file after success, failure or interruption. Stop all campaign processes before cleanup; never reuse an inventory for a different campaign. On shell restart, select the retained path from the same campaign. If the inventory is missing, empty, incomplete or cannot be trusted, stop and investigate; do not guess IDs or delete anything.

The integration campaign exercises the real controller, not just direct SQL. Its rollback case commits a Bronze baseline and its Silver result, commits later synthetic runs, injects failure after transformation writes and before commit, and checks through a separate connection that both Bronze runs and the prior Silver state survive unchanged, the failed run has no marker, and later pending work is not processed. A subsequent successful retry must process the failed run exactly once. Its ordering cases submit several committed runs out of extraction order, invoke the controller once, inspect version values and run lineage in `(extraction_completed_at, started_at, run_id)` order, and confirm that a second invocation changes nothing. The Lead Engineer's recorded suite result is below.

The following validates an inventory snapshot for owner-only cleanup. Confirm it belongs solely to the completed synthetic campaign before continuing. It creates no database connection and does not print IDs:

```powershell
$rows = @(Get-Content -LiteralPath $inventoryPath | ForEach-Object { $_ | ConvertFrom-Json })
$uuid4 = '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$'
if ($rows.Count -eq 0) { throw 'Empty inventory; stop and investigate.' }
$runs = @($rows | ForEach-Object { $_.run_id })
$entries = @($rows | ForEach-Object { $_.pages.exercise_entries } | Select-Object -Unique)
$sessions = @($rows | ForEach-Object { $_.pages.workout_log } | Select-Object -Unique)
$exercises = @($rows | ForEach-Object { $_.pages.exercise } | Select-Object -Unique)
foreach ($group in @(@($runs), @($entries), @($sessions), @($exercises))) {
    if ($group.Count -eq 0 -or @($group | Where-Object { $_ -notmatch $uuid4 }).Count -ne 0) { throw 'Invalid inventory; stop and investigate.' }
}
if (@($runs | Sort-Object -Unique).Count -ne $runs.Count) { throw 'Duplicate run ID; stop and investigate.' }
$runCsv = $runs -join ','; $entryCsv = $entries -join ','
$sessionCsv = $sessions -join ','; $exerciseCsv = $exercises -join ','
```

Open a separate administrator session with `-W` for `gym_v2_test`, supplying the four validated comma-separated snapshots as psql variables. Substitute the locally installed `$psql` path; never put the administrator password in a variable or file:

```powershell
& $psql -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 -v "runs=$runCsv" -v "entries=$entryCsv" -v "sessions=$sessionCsv" -v "exercises=$exerciseCsv"
```

In that session, run the single guarded transaction below. It rejects a wrong database or identity and invalid inventories, locks all nine tables before checking for rows outside the inventory, and deletes only inventoried fixture rows in foreign-key order. The NULL-element checks are an additional safeguard; the reported execution evidence does not establish that those particular checks were exercised. Keep all other test writers stopped until the independent verification completes. If a guard, timeout or command fails, stop and retain the inventory; close or roll back the transaction. Never truncate tables or grant DELETE to runtime roles.

```sql
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SELECT set_config('gym_v2.cleanup_runs', :'runs', true) IS NOT NULL,
       set_config('gym_v2.cleanup_entries', :'entries', true) IS NOT NULL,
       set_config('gym_v2.cleanup_sessions', :'sessions', true) IS NOT NULL,
       set_config('gym_v2.cleanup_exercises', :'exercises', true) IS NOT NULL;
DO $guard$
DECLARE
    v_runs uuid[] := string_to_array(current_setting('gym_v2.cleanup_runs'), ',')::uuid[];
    v_entries uuid[] := string_to_array(current_setting('gym_v2.cleanup_entries'), ',')::uuid[];
    v_sessions uuid[] := string_to_array(current_setting('gym_v2.cleanup_sessions'), ',')::uuid[];
    v_exercises uuid[] := string_to_array(current_setting('gym_v2.cleanup_exercises'), ',')::uuid[];
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres' OR current_user <> 'postgres'
       OR coalesce(cardinality(v_runs), 0) = 0 OR coalesce(cardinality(v_entries), 0) = 0
       OR coalesce(cardinality(v_sessions), 0) = 0 OR coalesce(cardinality(v_exercises), 0) = 0
       OR array_position(v_runs, NULL) IS NOT NULL OR array_position(v_entries, NULL) IS NOT NULL
       OR array_position(v_sessions, NULL) IS NOT NULL OR array_position(v_exercises, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Cleanup identity or inventory guard failed.';
    END IF;
    LOCK TABLE bronze.ingestion_runs, bronze.source_records,
        silver.exercises, silver.workout_sessions, silver.exercise_entries,
        silver.measurement_versions, silver.relationship_history,
        silver.validation_issues, silver.processed_runs IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM bronze.ingestion_runs WHERE NOT (run_id = ANY(v_runs)))
       OR EXISTS (SELECT 1 FROM bronze.source_records WHERE NOT (run_id = ANY(v_runs)) OR NOT (page_id = ANY(v_entries || v_sessions || v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.exercises WHERE NOT (page_id = ANY(v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.workout_sessions WHERE NOT (page_id = ANY(v_sessions)))
       OR EXISTS (SELECT 1 FROM silver.exercise_entries WHERE NOT (page_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.measurement_versions WHERE NOT (run_id = ANY(v_runs)) OR NOT (entry_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.relationship_history WHERE NOT (run_id = ANY(v_runs)) OR NOT (entry_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.validation_issues WHERE NOT (run_id = ANY(v_runs)) OR NOT (page_id = ANY(v_entries || v_sessions || v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.processed_runs WHERE NOT (run_id = ANY(v_runs))) THEN
        RAISE EXCEPTION 'Cleanup identity or inventory guard failed.';
    END IF;
    DELETE FROM silver.validation_issues WHERE run_id = ANY(v_runs);
    DELETE FROM silver.relationship_history WHERE run_id = ANY(v_runs) AND entry_id = ANY(v_entries);
    DELETE FROM silver.measurement_versions WHERE run_id = ANY(v_runs) AND entry_id = ANY(v_entries);
    DELETE FROM silver.exercise_entries WHERE page_id = ANY(v_entries);
    DELETE FROM silver.workout_sessions WHERE page_id = ANY(v_sessions);
    DELETE FROM silver.exercises WHERE page_id = ANY(v_exercises);
    DELETE FROM silver.processed_runs WHERE run_id = ANY(v_runs);
    DELETE FROM bronze.source_records WHERE run_id = ANY(v_runs) AND page_id = ANY(v_entries || v_sessions || v_exercises);
    DELETE FROM bronze.ingestion_runs WHERE run_id = ANY(v_runs);
END;
$guard$;
COMMIT;
```

After commit, open a **separate** test-runtime connection with the protected runtime password file:

```powershell
& $psql -X -w -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_test -v ON_ERROR_STOP=1
```

In that session, verify its identity and all nine table counts independently:

```sql
BEGIN READ ONLY;
DO $identity$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'gym_v2_test_runtime'
       OR current_user <> 'gym_v2_test_runtime' THEN
        RAISE EXCEPTION 'Cleanup verification identity is incorrect.';
    END IF;
END;
$identity$;
SELECT (SELECT count(*) FROM bronze.ingestion_runs) AS bronze_runs,
       (SELECT count(*) FROM bronze.source_records) AS bronze_observations,
       (SELECT count(*) FROM silver.exercises) AS exercises,
       (SELECT count(*) FROM silver.workout_sessions) AS sessions,
       (SELECT count(*) FROM silver.exercise_entries) AS entries,
       (SELECT count(*) FROM silver.measurement_versions) AS measurements,
       (SELECT count(*) FROM silver.relationship_history) AS relationships,
       (SELECT count(*) FROM silver.validation_issues) AS issues,
       (SELECT count(*) FROM silver.processed_runs) AS processed;
COMMIT;
```

All counts must be zero for this initially empty, isolated campaign. Retain the inventory until this independent check succeeds. If interrupted, revalidate the same inventory and repeat the scoped procedure after confirming no test or cleanup transaction remains active.

## Verification evidence

The Lead Engineer independently reported these executed checks. The implementation agent's earlier offline regression returned 836 passed and 142 skipped in 3.20 seconds; the implementation agent did not execute the PostgreSQL operations or live processing. Procedures above describe how to reproduce checks, not additional execution evidence.

- Offline regression: **836 passed, 142 skipped in 3.47 seconds**. Dedicated Silver PostgreSQL integration: **89 passed in 95.86 seconds**.
- Fresh test schema installation succeeded. All seven Silver tables had the expected ownership and effective runtime permissions, and no scratch schema remained after initial setup.
- Repeat setup succeeded with existing synthetic records. Normalized Bronze and Silver database snapshots matched before and after setup.
- Intentional default-expression schema drift was rejected with psql exit code 3. The original default was restored, setup succeeded, and normalized snapshots matched. An intentional unauthorized DELETE grant was likewise rejected with psql exit code 3; the original permissions were restored, setup succeeded, and normalized snapshots matched.
- The initial synthetic cleanup was rejected before deletion due to ambiguous PL/pgSQL variable naming. Corrected guarded cleanup committed successfully. Independent test-runtime verification found zero rows in all nine test tables.
- Authorized development schema setup and initial Silver processing succeeded. Aggregate Bronze-to-Silver entity counts reconciled; validation issues were recorded and affected entries were excluded from reporting. A development rerun processed zero additional runs, and independent verification found all nine development table counts unchanged.
- Pre-transformation and post-transformation backup archives were created, confirmed nonempty, and their archive catalogs were inspected successfully.

## Verification limits

The development rerun comparison covered counts, not complete row-level contents. Backup restoration and all 33 broader pipeline acceptance cases were unverified at Issue #20; see the [current verification record](manual-pipeline-validation.md) for later evidence and its limits. Second-machine reproduction remains unverified. Runtime INSERT privileges do not establish database-enforced historical immutability. Missing mapped timestamps were tested using synthetic Bronze fixtures, not end-to-end Notion extraction. Incomplete-pair progression eligibility and other Gold calculations, Power BI, and automation remain outside Issue #20.
