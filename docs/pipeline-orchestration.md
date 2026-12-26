# Pipeline orchestration

The Python entry point coordinates the existing schema verifier, Notion extractor, Bronze loader, Silver transformer and Gold publisher. It records local operational events and attempts local failure notifications; separate [scheduling](pipeline-scheduling.md) can invoke it. It does not refresh Power BI or run a monitoring service. Use the configured project Python environment and the prerequisites in the [Notion](notion-schema-verification.md), [Bronze](bronze-ingestion.md), [Silver](silver-transformation.md) and [Gold](gold-publication.md) guides. The recorded synthetic database campaign is described separately below; owner-executed live orchestration evidence is recorded in the [scheduling guide](pipeline-scheduling.md).

Windows notification-area balloons are attempted after the execution lock is released. Fixed messages identify the stage and elapsed time without including exceptions or private identifiers. A retained incomplete execution is an investigation warning, not proof of failure; it is reported even when older history is uncertain. Uncertain or expired history alone does not trigger that warning. Delivery requires a suitable interactive Windows session and notification settings, and a successful subprocess does not prove the notification appeared. Delivery failure or timeout leaves the original result and recovery guidance unchanged.

For a reproducible notification-only check in an interactive Windows session, run `.venv/Scripts/python.exe -c "from scripts.local_notifications import notify; notify('failure', 'EXTRACTION', 1)"` from the repository root. This uses a fictional fixed message and does not run the pipeline. Verify the visible notification and Windows notification settings independently; subprocess completion alone is insufficient. Mocked Issue #40 notification, shortcut, orchestration, logging and locking checks reported **152 passed, 2 skipped** with all seven database opt-ins disabled. Those checks did not display a real notification or establish live operation.

On December 23, 2026, the owner independently observed a native Windows failure notification with sanitized extraction-stage information and an incomplete-execution notification that did not assert confirmed failure. This observed delivery is separate from the automated mock tests and does not establish scheduled notification delivery. The owner also ran the full offline regression with all seven database opt-ins disabled: **1,123 passed, 262 skipped in 38.50 seconds**, exit code 0.

## Environments and execution

Choose an environment explicitly. The development command requires a private schema configuration, the existing Notion and database authentication setup, and both live authorizations. Supply the configuration path locally; do not share it or credentials:

```bash
.venv/Scripts/python.exe -B -m scripts.run_pipeline --environment dev \
  --config '<local-configuration-path>' --allow-live-extraction --allow-live-processing
```

The verifier checks the configuration and live metadata. The extractor performs its own schema revalidation and then extracts workouts once. Bronze prepares one run with a new UUID and UTC-aware extraction timestamps; its existing controller owns persistence and retries. Silver processes all pending runs using its existing separate transactions. Gold owns its publication transaction. A failure stops subsequent stages; earlier commits are not undone. A zero Silver count and a verified unchanged Gold publication are successes.

Synthetic mode loads the repository's fictional configuration, metadata and extraction from fixed paths; it does not contact Notion or use a private configuration. **It writes to the test database; it is not a dry run.** It uses the existing restricted test pipeline and Gold identities. The schemas, permissions and local authentication described in the linked guides must already be configured. Never point this campaign at development data.

Before a synthetic campaign, stop all other writers and verify that all 12 Bronze, Silver and Gold test tables are empty using the existing [Gold campaign checks](gold-publication.md#proposed-synthetic-verification). Maintain exclusive operational control for the entire campaign and cleanup: the preflight reads are not a cross-stage lock. The inventory must be a new, unique file directly in Python's system temporary directory, protected by the current user's Windows permissions. Inspect and restrict that directory's ACL as needed before use; do not place an inventory in a shared or untrusted location. The inventory contains fictional payloads and identifiers; keep it local and retain it after failure or interruption.

For a new campaign in Git Bash, generate a fresh path without creating the file; strip Windows carriage returns before exporting it:

```bash
inventory_path="$(.venv/Scripts/python.exe -B -c 'import os,tempfile,uuid; print(os.path.join(tempfile.gettempdir(), "gym-v2-orchestration-" + str(uuid.uuid4()) + ".jsonl"))')"
inventory_path="${inventory_path%$'\r'}"
if [[ "$inventory_path" == *$'\r'* ]]; then printf '%s\n' 'Invalid inventory path.' >&2; exit 1; fi
export GYM_V2_ORCHESTRATION_INVENTORY="$inventory_path"
.venv/Scripts/python.exe -B -m scripts.run_pipeline --environment synthetic-test --allow-test-write
```

The first invocation creates the inventory exclusively. Before writing Bronze, the CLI checks the test tables for unaccounted identities and reconciles each committed Bronze run with all its inventoried observations. An inventoried attempt with no persisted run or observations is allowed. The CLI rejects a nonempty inventory without its final newline, checks its size before appending, then flushes, synchronizes and revalidates the complete file before persistence. Reruns of the same campaign use that same trusted file; each invocation creates a new Bronze run. They are distinct from the Bronze controller's exact replay of the same prepared run. Identical data should not create a new Silver measurement version, although Gold publication metadata can advance. If the inventory is missing, incomplete, modified by an untrusted party or inconsistent with the database, stop and investigate; do not create a replacement or delete data to make the checks pass. These controls assume the owner protects the inventory and prevents concurrent writers; they do not establish isolation against another process using the same account.

## Summary, failures and recovery

Output uses fixed stage labels and `SUCCESS`, `FAILED` or `SKIPPED`. Exit code `0` means every required stage succeeded; `1` means a pipeline, logging or lock error; `2` means arguments were rejected; `3` means another execution held the lock; an interrupt returns `130`. See the [scheduling guide](pipeline-scheduling.md) for lock scope and proposed task setup. A representative successful first-run summary is:

```text
Environment: synthetic-test
SCHEMA: SUCCESS
EXTRACTION: SUCCESS
BRONZE: SUCCESS
SILVER: SUCCESS
GOLD: SUCCESS
Silver runs processed: 1
Gold: REBUILT
Overall: SUCCESS
```

When there is no pending work, Silver can instead report zero processed runs, and Gold can report `UNCHANGED` after verifying its existing publication; both are successful. Each fresh orchestrated extraction normally creates a new Bronze run, so those no-op outcomes are not assumed for a first run or an ordinary rerun.

The output omits configuration paths, exception details and source identifiers. An unresolved Bronze commit or an invalid result returned after persistence may show the application-generated run UUID as the recovery reference. Stop and follow the read-only investigation in the [Bronze guide](bronze-ingestion.md); do not blindly restart. An unresolved Silver or Gold commit likewise requires investigation using the respective guide. A failure or interruption does not prove rollback, and a successful earlier stage can remain committed. The orchestrator adds no automatic recovery or whole-pipeline transaction.

## Local operational events

Each authorized invocation creates an independent operational execution ID and appends JSON Lines to `data/private/logs/pipeline.jsonl`. The existing `/data/private/` Git exclusion covers the log and its backups. Help and rejected arguments create no log. The fixed destination rejects symbolic links and Windows junctions in its checked directories and log files, and existing log files with multiple hard links. Restrict directory and file permissions to the current Windows account and necessary system administrators, and recheck inherited permissions after creation; see the [local PostgreSQL guide](local-postgresql-setup.md) for Windows ACL guidance. These local permissions do not protect against unrestricted processes running under the same account.

Events contain a UTC-aware `timestamp`, operational `execution_id`, validated `environment`, `event`, `status`, and nonnegative monotonic `elapsed_seconds`. Stage events include `stage`; stage outcomes also include `stage_elapsed_seconds`. Terminal events include `exit_code`. Failure categories, where applicable, are fixed to `STAGE_FAILURE` or `INTERRUPTED`. No configuration paths, credentials, raw exceptions, source IDs, Bronze recovery UUIDs or workout records are logged. For example, this fictional terminal event illustrates the structure:

```json
{"timestamp":"2026-01-01T00:00:00+00:00","execution_id":"00000000-0000-4000-8000-000000000001","environment":"synthetic-test","event":"execution_end","status":"SUCCESS","elapsed_seconds":1.25,"exit_code":0}
```

The active file rotates at 5 MiB, retaining at most five backups named `pipeline.jsonl.1` through `pipeline.jsonl.5`. On startup, retained files are inspected together for a start without a terminal event. Such a candidate has an **unknown outcome** and may still be active; it is not proof of failure or rollback. The current invocation is excluded. A warning also appears if retained history is malformed, truncated, contradictory or may have expired. Retained boundaries are checked in order and for consistent environments and outcomes; a terminal whose older start has expired is not by itself contradictory. Older events can expire, so absence of a warning does not prove every historical run completed. An unterminated active file prevents new logging until the owner investigates it.

Inspect the local active file and retained backups in chronological order, oldest backup first, without sharing them unnecessarily. Correlate only the operational IDs and fixed stage states; use the relevant recovery guide to investigate database state. Avoid automatic restarts. Initial log creation and the first event must succeed before pipeline work begins. A write, flush or rotation failure stops further work, reports a fixed diagnostic and prevents a successful exit; already committed changes remain in place. A failed or interrupted final flush can leave bytes visible even though their durable persistence was not confirmed, so reconcile a terminal event with the actual CLI result. Logging stops on interruption rather than appending another potentially contradictory outcome. If the pipeline had already failed, its existing failure and recovery guidance are preserved. No recursive logging or automatic recovery is attempted.

## Proposed integration campaign and cleanup

The isolated integration test requires the existing PostgreSQL and Gold opt-ins plus a dedicated orchestration opt-in. It creates a fresh inventory and verifies an initially empty test database using both restricted identities. Use a fresh path generated as above, but do **not** run the synthetic CLI first. With all unrelated database opt-ins disabled, a proposed Git Bash command is:

```bash
export GYM_V2_GOLD_TEST_INVENTORY="$inventory_path"
GYM_V2_RUN_POSTGRES_TESTS=1 GYM_V2_RUN_GOLD_TESTS=1 \
GYM_V2_RUN_ORCHESTRATION_TESTS=1 GYM_V2_RUN_SILVER_TESTS=0 \
GYM_V2_RUN_REPORTING_TESTS=0 GYM_V2_RUN_REPORTING_WRITE_PROBES=0 GYM_V2_RUN_P4_TESTS=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/test_run_pipeline_integration.py -q
```

The campaign retains its inventory and synthetic database rows; it does not clean up automatically. After it stops, keep all writers stopped and follow the complete [owner-only guarded cleanup](gold-publication.md#owner-only-synthetic-cleanup) using the same `inventory_path`. Validate the inventory, perform the scoped transaction only against the verified test database, and independently check all twelve tables after commit with the restricted runtimes. If no run was inventoried or the inventory is untrusted, stop and investigate rather than forcing cleanup. Never use `TRUNCATE` or delete unrelated rows.

## Recorded synthetic campaign evidence

On December 22, 2026, the owner executed the synthetic PostgreSQL integration campaign: **1 passed in 8.83 seconds**. Both restricted runtime identities were verified, and all 12 persisted tables were empty before the campaign.

The campaign recorded eight distinct inventoried Bronze runs and 24 source observations; Silver processed all eight runs. Four fictional measurement versions were retained: 60, 62.5, 65 and 67 kg, each paired with 8 repetitions. The identical rerun, accepted correction, invalid-correction quarantine, Gold rollback, Silver rollback and recovery checks passed. The final Gold progression was 67 kg × 8, with one duration record. The publication matched the latest Bronze run and covered all eight processed runs.

The owner committed guarded inventory-based cleanup. Independent post-commit checks through both restricted runtime accounts confirmed all 12 tables were empty.

## Offline checks and limitations

Before operational logging was added, the Issue #34 focused offline suite reported **67 passed, 1 skipped** and the full offline regression reported **1,013 passed, 261 skipped**. All seven database opt-ins were disabled. These checks use mocks and fictional fixtures and do not themselves prove database transactions, Notion connectivity or live end-to-end operation; the owner-executed synthetic database evidence is recorded above.

Notion pagination is not an atomic snapshot. Controlled live orchestration and on-demand development task execution were verified on December 27, 2026. Permanent daily scheduling is enabled. A full uninterrupted time-triggered live run remains unverified. The separate scheduler and shared execution lock have synthetic evidence in the scheduling guide; automatic report refresh, durable recovery and production readiness are not established.

```bash
GYM_V2_RUN_POSTGRES_TESTS=0 GYM_V2_RUN_GOLD_TESTS=0 GYM_V2_RUN_SILVER_TESTS=0 \
GYM_V2_RUN_REPORTING_TESTS=0 GYM_V2_RUN_REPORTING_WRITE_PROBES=0 GYM_V2_RUN_P4_TESTS=0 \
GYM_V2_RUN_ORCHESTRATION_TESTS=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests -q
```
