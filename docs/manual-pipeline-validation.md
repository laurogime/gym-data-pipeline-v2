# Manual pipeline validation — Issue #24

This record distinguishes the Lead Engineer's executed campaign from procedures for a future run. The [acceptance checklist](definition-of-done.md) remains the authority for individual case status. Power BI is not implemented; evidence about Gold data does not establish dashboard behavior. The campaign's historical executions are not independently bound to captured working-tree content hashes.

## Executed manual campaign

The Lead Engineer reported that Notion schema verification passed for all three sources. An authorized live extraction returned 974 records, took one persistence attempt and 79.57 seconds. Independent Notion enumeration found 61 exercises, 802 exercise entries and 111 workout sessions; the page-identity sets matched Bronze exactly. All 958 previously observed page identities were retained and 16 were new. These checks cover pages visible to that enumeration, not deleted or inaccessible pages or an atomic Notion snapshot.

The latest Bronze-to-Silver identity reconciliation was 974/974. There were 799 eligible entries and three excluded entries with both required relations missing. Silver held 800 measurement versions, including one historical correction; all 800 were independently reconciled with their original Bronze measurement payloads. Gold progression had 788 rows with zero missing, unexpected or mismatching results; Gold duration had 111 rows with zero mismatches: 93 valid, nine suspect, five insufficient and four invalid. Daily progression had 788 independently verified rows.

The owner compared 521 historical progression and 74 duration results with the available V1 results. Direct matches covered 500 progression and 71 duration results; the remaining 21 and three matched through uniquely inferred session signatures. No analytical discrepancies were found at comparable V1 precision. Inferred signatures do not prove stable source identities or confirmed session renames.

### Unchanged live rerun

The owner then reported an unchanged extraction of 974 records, one attempt, 75.65 seconds and exit code 0. SHA-256 content comparisons matched for each of five selected datasets: latest Bronze observations, Silver measurement versions, Gold progression, Gold duration and daily progression. Publication metadata referenced the latest run.

| Measure | Before | After |
| --- | ---: | ---: |
| Bronze ingestion runs | 2 | 3 |
| Bronze observations | 1,932 | 2,906 |
| Silver processed runs | 2 | 3 |
| Silver measurement versions | 800 | 800 |
| Relationship history | 1,590 | 2,392 |
| Validation issues | 12 | 18 |
| Gold progression | 788 | 788 |
| Gold duration | 111 | 111 |
| Daily progression | 788 | 788 |

Counts alone do not establish row equality; the five content comparisons apply only to the listed datasets.

### Synthetic campaign and cleanup

The owner reports the Gold integration module returned **70 passed in 65.87 seconds**. Its synthetic campaign starts from fictional extraction snapshots, uses Bronze preparation and persistence and the real Silver and Gold controllers, and does not call the Notion extractor. Set 3 preservation for E10/E11 was independently verified in Silver. R2/R3 exercised the actual transactional Gold publisher, failed deliberately after its writes, verified rollback and then successfully retried.

For D1/D2, the owner approved a clarification without relaxing the required source timestamps: missing page creation metadata or null mapped creation timestamps must be rejected upstream before persistence. Separately, directly seeded synthetic Bronze records with insufficient mapped timestamps must retain the original downstream `INSUFFICIENT_DATA` and NULL-duration expectations. The downstream cases passed using those controlled fixtures; they are not accepted by the normal loader and do not demonstrate that malformed live records pass through the pipeline. Eight targeted offline upstream rejection checks were subsequently reported as **8/8 passed, exit code 0**; the temporary check used a broad `LoaderError` assertion, so its specificity is limited. The durable extractor and Bronze tests were then executed offline with all PostgreSQL opt-ins disabled: **11 passed, 125 deselected in 1.03 seconds**. They include valid controls, timestamp-specific error assertions and checks that invalid input reaches neither persistence nor a database connection.

To reproduce only the focused offline upstream checks, from the verified V2 repository:

```bash
GYM_V2_RUN_POSTGRES_TESTS=0 GYM_V2_RUN_SILVER_TESTS=0 GYM_V2_RUN_GOLD_TESTS=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider \
  tests/test_extract_notion_workouts.py tests/test_ingest_bronze.py -q \
  -k 'test_required_entry_timestamps_rejected_before_persistence or test_required_entry_timestamps_stop_extraction_before_persistence or test_valid_entry_timestamps_reach_mocked_persistence'
```

The cleanup inventory contained 78 runs, 88 entries, 66 sessions and 65 exercises. Interactive cleanup attempts did not persist successfully; the exact cause was not confirmed. A file-based, guarded cleanup succeeded with zero rows remaining before commit and exit code 0. Independent post-commit checks found all 12 synthetic test tables empty and all 12 development table counts preserved. Equal development counts do not prove complete row-level preservation.

### Final targeted campaign and cleanup

The owner ran a separate targeted Gold integration campaign with both PostgreSQL and Gold opt-ins enabled and the Silver opt-in disabled:

```bash
GYM_V2_RUN_POSTGRES_TESTS=1 \
GYM_V2_RUN_SILVER_TESTS=0 \
GYM_V2_RUN_GOLD_TESTS=1 \
.venv/Scripts/python.exe -B -m pytest \
    -p no:cacheprovider \
    tests/test_gold_integration.py \
    -q --tb=short -k 'test_issue24_final_'
```

The reported result was **7 passed, 70 deselected in 7.78 seconds**, exit code 0. Both test runtime authentication checks passed, and a fresh synthetic inventory was created. This result is separate from the earlier 70-pass campaign; it is not a single 77-test execution.

Initial attempts encountered wrapper configuration problems involving the runtime role argument, the inventory variable and password-file configuration. A later attempt was blocked by the empty-database safeguard. The existing 11 ingestion runs and 51 Bronze observations matched one retained synthetic inventory exactly; the pytest outcome for the campaign associated with that inventory was unavailable. Owner-authorized inventory-scoped cleanup succeeded, and independent checks confirmed that all 12 test tables were empty and all 12 development table counts were preserved. The confirmed seven-pass campaign then ran with a fresh inventory. These setup problems are not failed analytical assertions, and no result is inferred for the unconfirmed campaign.

After the confirmed campaign, the owner authorized guarded file-based, inventory-scoped cleanup. All 12 test tables were empty before commit; COMMIT succeeded with exit code 0. Independent post-commit verification confirmed all four runtime identities, zero rows in all 12 synthetic test tables, and unchanged counts in all 12 development tables; the verification exited 0. The recorded development counts were:

| Development table | Rows |
| --- | ---: |
| `bronze.ingestion_runs` | 3 |
| `bronze.source_records` | 2,906 |
| `silver.exercises` | 61 |
| `silver.workout_sessions` | 111 |
| `silver.exercise_entries` | 802 |
| `silver.measurement_versions` | 800 |
| `silver.relationship_history` | 2,392 |
| `silver.validation_issues` | 18 |
| `silver.processed_runs` | 3 |
| `gold.exercise_progression` | 788 |
| `gold.workout_duration` | 111 |
| `gold.publication_state` | 1 |

Unchanged counts do not establish complete row-level equality.

### Backup restoration

The owner created three protected archives and verified their checksums. The latest post-rerun archive was restored into a separate isolated local database in a reported six seconds. Complete row equality was verified for all 12 persisted tables and the daily reporting view; catalog comparison reported 13 relations, 109 columns, 124 constraints, 18 indexes, one view and zero functions. No non-superuser login role had CONNECT privileges on the restoration database. With owner approval, the temporary restoration database was removed; the development and synthetic test databases were retained, and checksums of all three archives still verified afterward.

The earlier two archives were not restored, original ownership and grants were intentionally excluded, and six seconds is not a full disaster-recovery time. Exact preservation against the original pre-execution backup has not been fully verified. Recovery on a replacement machine and reproduction on a second machine remain unverified.

## Case-by-case evidence

The references below identify assertions in [the Gold integration suite](../tests/test_gold_integration.py). The 70-pass module result and the seven-pass targeted result are separate owner-reported executions; neither is independently tied to a captured working-tree content hash. Dashboard gaps remain explicit.

**Verified:** E1–E11, D1–D8 under the clarified D1/D2 contract, N2, N3, N5, N6 and R1–R3 (26 cases). **Partial:** N1 and N4, whose M1 assertions passed but whose dashboard portions remain pending M2 (two cases). **Not run:** P1–P5 (five cases). All 28 M1-specific case requirements have supporting execution evidence. These labels do not claim complete source-to-dashboard acceptance: the synthetic Gold campaign starts from extraction snapshots rather than calling the real extractor in each case. The D1/D2 upstream rejection and downstream compatibility checks were intentionally separate.

| Case | Executed evidence and limit |
| --- | --- |
| E1 | `test_issue24_final_progression_sessions_and_exercises`: 65 × 6 in the combined three-session, two-exercise fixture. |
| E2 | The same combined fixture: 30 × 8. |
| E3 | The same combined fixture: 62.5 × 8. |
| E4 | The same combined fixture: 67.5 × 5. The exact four rows, winning entries and sets are checked. |
| E5 | `test_progression_approved_individual_cases`: 65 × 9 wins on repetitions. |
| E6 | The same individual-case test: 67.5 × 8 wins on repetitions. |
| E7 | `test_issue24_final_winning_entry_and_set`: one 40 × 10 row, with Entry B and Set 1 as the winner. |
| E8 | Individual-case test: incomplete first set excluded, 65 × 8 wins. |
| E9 | Individual-case test: incomplete second set excluded, 60 × 10 wins. |
| E10 | Individual-case test: 65 × 6, excluding higher Set 3; owner independently verified Set 3 in Silver. |
| E11 | Individual-case test: no progression row despite complete Set 3; owner independently verified Set 3 in Silver. |
| D1 | `test_missing_entry_timestamps_are_preserved_downstream` checks two directly seeded missing mapped times, `INSUFFICIENT_DATA` and NULL. The focused offline extractor and Bronze tests separately passed for two invalid entries under both required timestamp forms. |
| D2 | The same downstream test checks one missing mapped time and the same classification. The focused offline extractor and Bronze tests separately passed for one invalid entry under both required timestamp forms. |
| D3 | `test_duration_classification_including_fractional_boundaries`: equal entry timestamps yield suspect and NULL. |
| D4 | Same test: 299 seconds yields suspect and NULL. |
| D5 | Same test: 300 seconds yields valid and 300 seconds. |
| D6 | `test_issue24_final_local_duration_boundaries`: Philippine-local midnight crossing yields valid and 1,800 seconds. The earlier elapsed-time fixture crossed UTC midnight, not Philippine midnight. |
| D7 | The same parametrized test: exactly ten hours on one Philippine-local day yields valid and 36,000 seconds. |
| D8 | The same parametrized test: ten hours and one second on one Philippine-local day yields invalid and NULL. |
| N1 | `test_invalid_correction_and_completed_only_change` checks 100 × 5 retained in history and 90 × 5 current in Gold. Dashboard suppression is unverified. |
| N2 | The same test checks that the rejected edit is flagged and 90 × 5 remains current. |
| N3 | `test_new_invalid_entry_is_retained_flagged_and_excluded` checks no accepted version and exclusion while a valid entry proceeds. |
| N4 | `test_completed_only_change_does_not_add_measurement_version` compares full measurement history, progression, duration and daily view. Dashboard behavior is unverified. |
| N5 | `test_issue24_final_link_recovery`: an initially missing session link is retained and flagged, then resolves on the same entry; an unchanged rerun adds no duplicate versions or progression rows. |
| N6 | The same parametrized test: an unresolved link is retained and flagged, then resolves when its referenced session appears; the original session is preserved and an unchanged rerun adds no duplicates. |
| R1 | `test_same_source_reingestion_preserves_measurement_and_reporting_rows` checks an unchanged synthetic rerun; the owner also verified the selected live rerun datasets above. |
| R2 | `test_actual_controller_rollback_retry_and_complete_noop` injects failure after actual Gold writes and checks the previous committed snapshot. |
| R3 | The same controller test checks one corrected 62.5 × 8 row, unchanged accepted history after retry and a subsequent no-op. |
| P1 | M2 dashboard default and week selection: not tested. |
| P2 | `test_philippine_week_boundaries_and_daily_tie_under_nonlocal_timezone` covers Gold date/week data; the report remains untested. |
| P3 | The same test covers equal-weight daily selection and retained session rows; report display and visible label remain untested. |
| P4 | The dashboard's empty-state message and no-zero-point behavior remain untested. |
| P5 | `test_daily_winner_preserves_sessions_and_is_timezone_independent` covers Gold ranking and retained sessions; report display and visible label remain untested. |

### Reproducing the targeted cases

The seven targeted cases were executed as recorded above. Dashboard behavior for N1/N4 and P1–P5 remains M2 scope.

The following is a proposed owner execution, not a recorded result. First follow the [Gold campaign prerequisites and cleanup procedure](gold-publication.md#proposed-synthetic-verification): verify the test database is empty across all 12 persisted tables, stop parallel writers, and configure protected test runtime authentication. From the verified repository in Git Bash, select a fresh inventory path; the fixture creates it exclusively and records synthetic identities before committing:

```bash
inventory_path="$(.venv/Scripts/python.exe -B -c 'import tempfile,uuid,os; print(os.path.join(tempfile.gettempdir(), "gym-v2-gold-" + str(uuid.uuid4()) + ".jsonl"))')"
inventory_path="${inventory_path%$'\r'}"
if [[ "$inventory_path" == *$'\r'* ]]; then printf '%s\n' 'Inventory path contains an unexpected carriage return.' >&2; exit 1; fi
export GYM_V2_GOLD_TEST_INVENTORY="$inventory_path"
GYM_V2_RUN_POSTGRES_TESTS=1 GYM_V2_RUN_SILVER_TESTS=0 GYM_V2_RUN_GOLD_TESTS=1 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/test_gold_integration.py -q -k 'test_issue24_final_'
```

Retain the inventory after success, failure or interruption until its guarded cleanup has been independently verified. Do not assume an inventory count before the campaign; stop and investigate if it is missing or untrusted. Do not publish the inventory or its identifiers.

## Reproducing a future campaign

These are proposed procedures, not additional results. Obtain separate owner authorization for each live extraction, database write, synthetic campaign, cleanup and restoration. Confirm the V2 repository, expected branch and origin, environment, database and runtime identities before work. Keep credentials, private configuration, inventories, records and backup contents local; share only safe aggregates. Take verified protected backups before changes and stop on an unexpected identity, mismatch, uncertain commit or test failure.

1. Follow [Notion schema verification](notion-schema-verification.md) and [Bronze ingestion](bronze-ingestion.md) for secure token handling, approved configuration, complete extraction and the single transactional load. Reconcile source counts and identity sets privately, without treating pagination as an atomic snapshot.
2. Follow [Silver validation](silver-transformation.md) and [Gold publication](gold-publication.md) in order using the approved runtime accounts. Independently reconcile Bronze-to-Silver identities, accepted measurement versions to Bronze payloads, and complete Gold progression, duration and daily results to the approved calculations. Retain only aggregate evidence in shared reports.
3. Repeat an approved unchanged live run only when authorized; compare complete selected datasets and publication lineage as well as counts. A changed count in append-only observation history is expected and is not itself an analytical change.
4. For synthetic acceptance, use the isolated test database, separate opt-ins and a fresh protected inventory. Follow the [Gold synthetic campaign and cleanup instructions](gold-publication.md#proposed-synthetic-verification). Review each assertion against the checklist, including D1/D2's separately tested upstream and downstream contracts. Run the module in its documented order and preserve actual commands and results. Do not infer a passing dashboard test from a Gold-only check.
5. Stop all writers before the owner validates the retained synthetic inventory and performs the documented scoped, guarded cleanup. Verify test tables independently after commit and compare development data against the strongest available baseline. Counts alone cannot demonstrate complete row preservation. Do not repeat a failed or uncertain cleanup blindly.
6. Independently checksum protected archives and restore an approved archive into a separate isolated database. Confirm identity and access restrictions, compare all persisted rows, the reporting view and catalogs, and separately verify any required owners and grants if the restore includes them. Record total recovery steps as well as restore duration. Remove a temporary restoration database only with explicit owner approval and verify cleanup and archive checksums afterward.

Power BI and daily automation are not implemented. No claim of M1 or production readiness follows solely from these results; open case-specific and broader release checks remain in the [checklist](definition-of-done.md).
