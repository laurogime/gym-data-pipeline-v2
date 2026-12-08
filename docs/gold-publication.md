# Gold publication

Issue #22 builds stored, reporting-ready Gold results from committed Silver history. The two reporting tables and their publication state are rebuilt in one transaction so readers retain the last successful publication if a later attempt fails. The daily view reads only published Gold rows. This issue does not implement Power BI, scheduling, or automated refresh. At Issue #22 verification, the [33 pipeline acceptance cases](definition-of-done.md) were **Not run**; see the [current verification record](manual-pipeline-validation.md) for later evidence.

## Reporting contracts

| Object | Grain and columns |
| --- | --- |
| `gold.exercise_progression` | One qualifying session and exercise; session and exercise UUIDs and names, session timestamp, Philippine `reporting_date` and Monday `week_start`, paired `weight_kg` and `reps`, winning entry UUID and set number, and accepted measurement version and originating run UUID. |
| `gold.workout_duration` | One available workout session; session UUID, name and timestamp, Philippine date and week, eligible and timestamped entry counts, earliest and latest entry timestamps, exact `duration_seconds`, and `duration_status`. |
| `gold.publication_state` | At most one row, keyed by a TRUE singleton; latest source run UUID and extraction timestamps, its Silver processing timestamp, processed-run count, progression and duration row counts, and `published_at`. Before the first successful publication it is empty. |
| `gold.daily_exercise_progression` | One exercise and Philippine date; the winning published session, exercise, date and week, paired measurement, and measurement lineage. It reads `gold.exercise_progression` only. |

Stored tables carry copied names and reporting timestamps; queries do not depend on subsequent Silver edits. Identifiers and measurement lineage are checked at publication, rather than through cross-layer foreign keys. The reviewed definitions and exact constraints are in [006_gold_schema.sql](../sql/006_gold_schema.sql). `published_at` is the start time of the successful publication transaction (`CURRENT_TIMESTAMP`), not an extraction time or proof of an atomic Notion snapshot. A verified no-op preserves it.

For each reporting-eligible entry, the publisher uses its accepted associations and highest accepted measurement version. Both linked entities must be available. An allegedly eligible entry lacking a required association or measurement fails publication instead of disappearing in a join. Only complete weight/repetition pairs from Sets 1 and 2 qualify. The winning pair is chosen by weight descending, paired repetitions descending, entry UUID ascending, then set number ascending. Set 3 and the Completed checkbox do not affect progression; zero and decimal weights remain valid. New exercises need no code changes.

Duration uses eligible entry `created_time`, even when no set qualifies for progression. Available sessions with no eligible entries still receive a duration row. Fewer than two timestamped entries is `INSUFFICIENT_DATA`; elapsed time below 300 seconds is `SUSPECT_TIMESTAMP`; elapsed time above 36,000 seconds is `INVALID`; otherwise it is `VALID`. Only VALID duration is stored, as exact numeric seconds. Thresholds are applied before rounding and identical timestamps from different entries count separately.

Session reporting dates derive only from the Workout Log mapped timestamp, converted to `Asia/Manila`; week start is Monday. A missing session timestamp leaves date and week NULL while retaining session-level results. The daily view excludes NULL dates and ranks by weight, paired repetitions, then session UUID; session-level rows remain intact. Entry reporting timestamps are never substituted with Bronze source timestamps. The current extractor and loader reject missing mapped timestamps: synthetic Bronze fixtures can establish downstream D1/D2 compatibility only, not end-to-end acceptance.

## Security and setup

Gold uses the designated environment-specific `gym_v2_dev_gold_runtime` or `gym_v2_test_gold_runtime` login. The connection helper retains the fixed loopback endpoint, SCRAM authentication, protected runtime password-file setup, conflict checks, verified database/session/effective identity, and idle transaction behavior. No administrator option is available through Python. Gold runtime receives SELECT on the two Bronze tables and only the five Silver tables required for publication; it receives SELECT/INSERT/DELETE on the two Gold reporting tables, SELECT/INSERT/UPDATE on publication state, and SELECT on the daily view. It has no upstream writes, schema CREATE, TRUNCATE, owner membership, or grant options. Existing runtime roles receive no Gold access.

The owner must separately authorize role provisioning, password setup and database operations. The existing Bronze and Silver setup validators recognize both the original pre-Gold state and the complete approved Gold grants; partial or excessive grants must fail closed. [007_gold_permissions.sql](../sql/007_gold_permissions.sql) is the transactional administrator setup entry point and includes [006_gold_schema.sql](../sql/006_gold_schema.sql). Review both files and the [Silver setup guide](silver-transformation.md#proposed-owner-setup-and-run) before any owner action. Setup requires PostgreSQL 18 on the approved loopback endpoint, existing approved owners and runtime roles, and pre-provisioned Gold logins. Do not use an administrator password in a file, environment variable, command line, or repository.

From a verified V2 checkout, Git Bash can use a locally chosen PostgreSQL executable even if it is not on PATH. Set `PSQL` to the installed executable if the first command finds none; the placeholder is not a real local path:

```bash
repo_root="$(git rev-parse --show-toplevel)"
git -C "$repo_root" remote get-url origin
PSQL="$(command -v psql.exe || command -v psql || true)"
if [ -z "$PSQL" ]; then PSQL='/path/to/PostgreSQL/bin/psql.exe'; fi
test -x "$PSQL" || { printf '%s\n' 'Set PSQL to the installed PostgreSQL client.' >&2; exit 1; }
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1
```

Confirm the root and origin before continuing. In the separately authorized administrator session, independently verify `current_database()`, `session_user`, `current_user`, existing role state, designated CONNECT boundaries, and the approved prerequisites. For a new test role, the following is a **proposed owner operation**, not evidence of execution:

```sql
CREATE ROLE gym_v2_test_gold_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
\password gym_v2_test_gold_runtime
GRANT CONNECT ON DATABASE gym_v2_test TO gym_v2_test_gold_runtime;
```

Use a unique password entered interactively. Provision the corresponding development role and CONNECT grant only after separate development approval. Add only runtime account entries to the existing protected password file using the [local PostgreSQL credential guidance](local-postgresql-setup.md). Never publish the file, its contents, or a private path.

After independent role/connection checks, invoke the reviewed setup as the administrator with an interactive password prompt:

```bash
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 -f "$repo_root/sql/007_gold_permissions.sql"
```

Verify all definitions, owners, direct and effective privileges, role memberships, PUBLIC ACLs, and the absence of leftover scratch objects independently. Check SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER and MAINTAIN on each approved object; schema USAGE and CREATE; and database CONNECT, CREATE and TEMPORARY, including grant options. Check both Gym databases and confirm that the pipeline runtime has no Gold access. Compare results to the exact matrix above, including the two Silver tables from which Gold has no access. Repeat setup with inventoried synthetic data, compare complete rows and normalized definitions before and after, and reject intentional drift only under separate owner authorization. Stop on any discrepancy; never drop or silently repair objects to force setup to pass. Repeat development setup only with separate approval and suitable backups.

The administrator creates the Gold definition-check reference schema with the Gold owner assigned, without temporarily granting that owner database CREATE. The reference schema is removed during successful setup or by transaction rollback on failure; verify that no such object remains.

The Gold integration campaign includes `test_effective_privilege_matrix_and_direct_acls` and `test_permission_denials_use_valid_rollback_protected_operations` for independent catalog, effective-right and SQLSTATE checks. The recovered execution result and the separately verified privilege-drift and cross-environment probes are recorded below.

## Publication and recovery

After separate Lead Engineer authorization and the protected Gold runtime credential setup:

```bash
.venv/Scripts/python.exe -B -m scripts.publish_gold --environment dev --allow-live-processing
```

The flag is a technical safeguard, not authorization itself. Use `--environment test` only for an approved synthetic test database. Importing the module does not connect. The publisher first acquires the same session advisory lock as Silver using a short transaction, ends that transaction while retaining the lock, and only then establishes its repeatable-read snapshot. It checks processed-run completeness and reuses the existing Silver audit-only path before any Gold write. It validates required Silver lineage and current publication metadata. A missing processed run or inconsistent history fails closed; a complete processed empty extraction may legitimately publish empty results.

The publisher rebuilds both tables and publication state with transactional DELETE/INSERT and one commit. For an unchanged source, it derives the expected progression and duration from the same snapshot and compares every analytical column in both directions, including NULLs, before accepting a no-op. Published rows and metadata then remain unchanged. For an older publication it checks saved measurement lineage and prior metadata, but cannot reconstruct every historical copied attribute from mutable Silver data; those checks do not prove historical contents are tamper-proof. Failure before commit rolls back all publication writes. An uncertain commit is reported without driver details; stop and investigate rather than blindly retrying. The lock is released on completion or connection closure. Bronze ingestion does not acquire this lock, so a Bronze run may arrive after the snapshot: publication is a consistent verified snapshot, not a guarantee that no later run exists.

### Read-only troubleshooting

- **Authentication:** Confirm the intended environment, approved Gold runtime identity, loopback endpoint and protected password-file configuration. Check file permissions without displaying credentials. Do not switch to an administrator account or put passwords in commands to work around a failure.
- **Lock timeout:** Stop and identify active Silver or Gold work using approved read-only activity and lock inspection. Avoid exposing query text or identifiers in reports. Let the owner resolve the competing session; do not terminate it or retry automatically.
- **Schema preflight:** Stop publication and have the owner compare approved Bronze, Silver and Gold definitions, processed-run completeness and lineage using read-only checks. The publisher may report only a generic failure, so the message alone may not identify the cause. Do not repair data, rerun setup or bypass validation to force a publication.
- **ACL failure:** Have the owner inspect direct and effective privileges, role memberships and the designated database identity against the setup matrix. Do not add grants or broaden access as a troubleshooting shortcut.
- **Uncertain commit:** Stop without retrying. Using a separate identity-verified read-only connection, have the owner check publication-state presence, whether its source matches the intended processed run, and whether stored and actual output counts agree. Compare both Gold tables with the expected results and prior known state only if that evidence is available, using aggregate or boolean checks without displaying rows, identifiers, names or workout values. A matching source and counts alone neither prove complete row equality nor establish that this particular attempt committed. If the expected state or transaction outcome cannot be established, leave it unresolved for investigation; do not assume rollback or success.

## Proposed synthetic verification

Run the complete offline suite with all three database opt-ins disabled. Existing Bronze, Silver and Gold database campaigns must run separately; finish and independently verify cleanup between campaigns. Gold integration requires both `GYM_V2_RUN_POSTGRES_TESTS=1` and `GYM_V2_RUN_GOLD_TESTS=1`, a verified empty synthetic `gym_v2_test` state across all twelve persisted tables, no parallel writers, protected runtime authentication, and a new inventory path in Python's temporary directory. The fixture creates the file exclusively and flushes and synchronizes each synthetic run and page inventory before any fixture can commit.

The following Git Bash sequence is a proposed owner action. Configure the protected test runtime password file separately; do not publish its path or contents:

```bash
GYM_V2_RUN_POSTGRES_TESTS=0 GYM_V2_RUN_SILVER_TESTS=0 GYM_V2_RUN_GOLD_TESTS=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests -q

inventory_path="$(.venv/Scripts/python.exe -B -c 'import tempfile,uuid,os; print(os.path.join(tempfile.gettempdir(), "gym-v2-gold-" + str(uuid.uuid4()) + ".jsonl"))')"
# Windows Python may emit CRLF to Git Bash; remove the terminal CR and reject any remaining CR.
inventory_path="${inventory_path%$'\r'}"
if [[ "$inventory_path" == *$'\r'* ]]; then printf '%s\n' 'Inventory path contains an unexpected carriage return.' >&2; exit 1; fi
export GYM_V2_GOLD_TEST_INVENTORY="$inventory_path"
GYM_V2_RUN_POSTGRES_TESTS=1 GYM_V2_RUN_SILVER_TESTS=0 GYM_V2_RUN_GOLD_TESTS=1 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/test_gold_integration.py -q
```

Retain the inventory and its path after success, failure, or interruption until cleanup has been independently confirmed. Do not reuse an inventory or use an existing private file. This sequence is proposed for a future campaign; the recovered historical result is described below and does not establish that the broader checklist passed. The mandatory R2/R3 case must execute the real publisher, confirm both corrected progression and duration and the new source metadata inside its transaction, inject failure after those writes and before commit, independently compare the entire prior Gold state and upstream history, then retry and confirm both corrected outputs, lineage and a subsequent no-op.

Independently reconcile each publication-state field against the processed Bronze run, Silver processing marker, actual output counts and the transaction's `CURRENT_TIMESTAMP`. Exercise initial publication, later publication, unchanged no-op, failed publication, recovery and complete empty extraction; check source ordering by extraction completion, start and run UUID, then reject inconsistent metadata without modifying the published state. Check count-preserving analytical corruption as well as missing or extra rows. These instructions are proposed checks for a future campaign; see the recovered historical evidence below for the execution result actually supplied.

Run the complete Gold integration module in its declared order without parallelism. The initial-state checks run first, and the deliberate Bronze-corruption check runs last; the campaign retains its synthetic state for the guarded cleanup below.

## Owner-only synthetic cleanup

Stop all test processes and writers. Confirm the retained inventory belongs only to this initially empty test campaign; if it is missing, incomplete or untrusted, stop and investigate. The inventory is JSON Lines containing a synthetic `run_id`, page arrays grouped by `exercise_entries`, `workout_log`, and `exercise`, and relation `targets`. Disable shell tracing before processing it. The following Python validation consumes it locally, rejects noncanonical or non-version-4 UUIDs, duplicate run IDs and missing/empty categories, and passes only validated synthetic IDs to the shell. Do not publish its output:

```bash
set +x
if ! inventory_text="$(.venv/Scripts/python.exe -B - "$inventory_path" <<'PY'
import json, sys, uuid

def valid(value):
    if not isinstance(value, str):
        raise ValueError('Inventory ID is not a string')
    parsed = uuid.UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError('Inventory ID is not a canonical version-4 UUID')
    return value

try:
    with open(sys.argv[1], encoding='utf-8') as handle:
        rows = [json.loads(line) for line in handle]
    runs = [valid(row['run_id']) for row in rows]
    names = ('exercise_entries', 'workout_log', 'exercise')
    pages = [sorted({valid(value) for row in rows for value in row['pages'][name]}) for name in names]
    for row in rows:
        for value in row['targets']:
            valid(value)
    if not runs or len(set(runs)) != len(runs) or any(not group for group in pages):
        raise ValueError('Inventory is empty or contains duplicate runs')
    sys.stdout.buffer.write('\n'.join(','.join(group) for group in (runs, *pages)).encode('ascii'))
except (OSError, ValueError, TypeError, KeyError):
    print('Inventory validation failed; stop and investigate.', file=sys.stderr)
    sys.exit(1)
PY
)"; then
  printf '%s\n' 'Inventory validation failed.' >&2
  exit 1
fi
# Remove Windows carriage returns before parsing values into shell array elements.
inventory_text="${inventory_text//$'\r'/}"
if [[ "$inventory_text" == *$'\r'* ]]; then printf '%s\n' 'Inventory transfer contains an unexpected carriage return.' >&2; exit 1; fi
mapfile -t inventory_values <<< "$inventory_text"
unset inventory_text
if [ "${#inventory_values[@]}" -ne 4 ]; then printf '%s\n' 'Inventory validation failed.' >&2; exit 1; fi
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 \
  -v "runs=${inventory_values[0]}" -v "entries=${inventory_values[1]}" \
  -v "sessions=${inventory_values[2]}" -v "exercises=${inventory_values[3]}"
```

In that interactive administrator session, use this single guarded transaction. It verifies the exact test identity and nonempty arrays, locks all twelve persisted tables before checking inventory scope and Gold lineage, and deletes only inventoried rows in dependency order. Never grant runtime DELETE upstream, use TRUNCATE, or drop schemas. If anything fails, roll back or close the connection, retain the inventory, and investigate.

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
        silver.measurement_versions, silver.relationship_history, silver.validation_issues, silver.processed_runs,
        gold.exercise_progression, gold.workout_duration, gold.publication_state IN SHARE ROW EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM bronze.ingestion_runs WHERE NOT (run_id = ANY(v_runs)))
       OR EXISTS (SELECT 1 FROM bronze.source_records WHERE NOT (run_id = ANY(v_runs)) OR NOT (page_id = ANY(v_entries || v_sessions || v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.exercises WHERE NOT (page_id = ANY(v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.workout_sessions WHERE NOT (page_id = ANY(v_sessions)))
       OR EXISTS (SELECT 1 FROM silver.exercise_entries WHERE NOT (page_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.measurement_versions WHERE NOT (run_id = ANY(v_runs)) OR NOT (entry_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.relationship_history WHERE NOT (run_id = ANY(v_runs)) OR NOT (entry_id = ANY(v_entries)))
       OR EXISTS (SELECT 1 FROM silver.validation_issues WHERE NOT (run_id = ANY(v_runs)) OR NOT (page_id = ANY(v_entries || v_sessions || v_exercises)))
       OR EXISTS (SELECT 1 FROM silver.processed_runs WHERE NOT (run_id = ANY(v_runs)))
       OR EXISTS (SELECT 1 FROM gold.workout_duration WHERE NOT (workout_session_id = ANY(v_sessions)))
       OR EXISTS (SELECT 1 FROM gold.publication_state p WHERE NOT (p.source_run_id = ANY(v_runs))
                  OR NOT EXISTS (SELECT 1 FROM silver.processed_runs s WHERE s.run_id = p.source_run_id))
       OR EXISTS (SELECT 1 FROM gold.exercise_progression p
                  WHERE NOT (p.workout_session_id = ANY(v_sessions)) OR NOT (p.exercise_id = ANY(v_exercises))
                     OR NOT (p.winning_entry_id = ANY(v_entries)) OR NOT (p.measurement_run_id = ANY(v_runs))
                     OR NOT EXISTS (SELECT 1 FROM silver.measurement_versions m
                                    WHERE m.entry_id = p.winning_entry_id AND m.version_number = p.measurement_version
                                      AND m.run_id = p.measurement_run_id)) THEN
        RAISE EXCEPTION 'Cleanup scope or lineage guard failed.';
    END IF;
    DELETE FROM gold.publication_state WHERE source_run_id = ANY(v_runs);
    DELETE FROM gold.exercise_progression WHERE workout_session_id = ANY(v_sessions) AND exercise_id = ANY(v_exercises)
        AND winning_entry_id = ANY(v_entries) AND measurement_run_id = ANY(v_runs);
    DELETE FROM gold.workout_duration WHERE workout_session_id = ANY(v_sessions);
    DELETE FROM silver.validation_issues WHERE run_id = ANY(v_runs);
    DELETE FROM silver.relationship_history WHERE run_id = ANY(v_runs) AND entry_id = ANY(v_entries);
    DELETE FROM silver.measurement_versions WHERE run_id = ANY(v_runs) AND entry_id = ANY(v_entries);
    DELETE FROM silver.exercise_entries WHERE page_id = ANY(v_entries);
    DELETE FROM silver.workout_sessions WHERE page_id = ANY(v_sessions);
    DELETE FROM silver.exercises WHERE page_id = ANY(v_exercises);
    DELETE FROM silver.processed_runs WHERE run_id = ANY(v_runs);
    DELETE FROM bronze.source_records WHERE run_id = ANY(v_runs) AND page_id = ANY(v_entries || v_sessions || v_exercises);
    DELETE FROM bronze.ingestion_runs WHERE run_id = ANY(v_runs);
    -- The campaign starts empty, so no rows may remain before committing cleanup.
    IF EXISTS (SELECT 1 FROM bronze.ingestion_runs)
       OR EXISTS (SELECT 1 FROM bronze.source_records)
       OR EXISTS (SELECT 1 FROM silver.exercises)
       OR EXISTS (SELECT 1 FROM silver.workout_sessions)
       OR EXISTS (SELECT 1 FROM silver.exercise_entries)
       OR EXISTS (SELECT 1 FROM silver.measurement_versions)
       OR EXISTS (SELECT 1 FROM silver.relationship_history)
       OR EXISTS (SELECT 1 FROM silver.validation_issues)
       OR EXISTS (SELECT 1 FROM silver.processed_runs)
       OR EXISTS (SELECT 1 FROM gold.exercise_progression)
       OR EXISTS (SELECT 1 FROM gold.workout_duration)
       OR EXISTS (SELECT 1 FROM gold.publication_state) THEN
        RAISE EXCEPTION 'Cleanup left rows in the synthetic test database.';
    END IF;
END;
$guard$;
COMMIT;
```

After commit, independently verify all twelve tables are empty. Use a separate verified test pipeline-runtime connection for the nine Bronze/Silver tables, following the [Silver cleanup verification](silver-transformation.md#proposed-synthetic-verification-and-cleanup); then use a separate verified test Gold-runtime connection for the three Gold tables. In each session first verify database, session and effective user. Do not infer cleanup from counts taken before the commit. Retain the inventory until both independent checks return zero; if interrupted, revalidate the same inventory, confirm no open cleanup transaction, and repeat the scoped procedure.

For the Gold half of that check, open `psql -w` with the protected test Gold-runtime credentials and run:

```sql
BEGIN READ ONLY;
DO $identity$
BEGIN
    IF current_database() <> 'gym_v2_test' OR session_user <> 'gym_v2_test_gold_runtime'
       OR current_user <> 'gym_v2_test_gold_runtime' THEN
        RAISE EXCEPTION 'Gold cleanup verification identity is incorrect.';
    END IF;
END;
$identity$;
SELECT (SELECT count(*) FROM gold.exercise_progression) AS progression,
       (SELECT count(*) FROM gold.workout_duration) AS durations,
       (SELECT count(*) FROM gold.publication_state) AS publications;
COMMIT;
```

All three results and the nine separately verified upstream results must be zero.

## Limits and evidence

The Lead Engineer supplied evidence of one synthetic cleanup campaign: validation found 78 run IDs, 88 entry IDs, 66 session IDs and 65 exercise IDs. The initial cleanup failed because Windows carriage returns reached the inventory transfer; the failed transaction was rolled back. After carriage-return correction and PostgreSQL UUID conversion, the guarded cleanup found all 12 targeted tables empty before commit and committed successfully. Independent post-commit checks found 12/12 tables empty as administrator, 9/9 Bronze and Silver tables empty as pipeline runtime, and 3/3 Gold tables empty as Gold runtime. Both restricted runtime accounts authenticated and their identities were verified. This evidence establishes the cleanup outcome independently of the analytical test results.

The Lead Engineer recovered the Gold PostgreSQL integration execution output: **70 passed in 65.80s (0:01:05)**. The transcript includes passing tests for effective privileges, rollback-protected permission denials, concurrency, Philippine reporting boundaries, measurement history, reruns and corruption rejection. The owner also recovered `PASS: Repeated setup preserved definitions and data.` A controlled schema drift probe produced `ERROR: Existing Gold table, constraint, index, or view definitions are incompatible.`, demonstrating that the incompatibility was rejected. Do not infer complete G20/G27 coverage from the repeated-setup result alone.

The Lead Engineer also verified that the test Gold runtime's connection to `gym_v2_dev` was denied specifically because it lacked CONNECT privilege, with exit code 2. In a separate uncommitted transaction, a temporary unauthorized UPDATE privilege was granted; the Gold validator rejected the drift with `ERROR: Existing Gold grants are incompatible.` Rollback succeeded, and the unauthorized privilege was confirmed absent. The owner confirmed that the Bronze, Silver and Gold schema validators executed without incompatibility errors and temporary schema-verification objects were removed as expected. This verifies current schema consistency; it does not establish an exact historical before-and-after restoration comparison.

The Lead Engineer's final offline regression result was **858 passed, 212 skipped in 3.64 seconds**. An earlier offline run reported **858 passed, 212 skipped in 3.74 seconds**, with all PostgreSQL opt-ins disabled. These historical executions are not tied to a captured implementation or working-tree content hash. Authored synthetic tests and proposed owner procedures alone are not evidence of execution. The implementation agent did not perform live Gold publication, PostgreSQL setup, integration tests or cleanup.

The runtime INSERT privileges do not enforce historical immutability, and an old publication cannot be fully reconstructed from mutable Silver data. Backup restoration was unverified at Issue #22; see the [current verification record](manual-pipeline-validation.md) for later restoration evidence and its limits. Second-machine reproduction remains unverified. Power BI, scheduling and end-to-end acceptance remain outside this issue.
