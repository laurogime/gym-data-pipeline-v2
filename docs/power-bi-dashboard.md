# Power BI dashboard: editable project

Issue #28 provides an editable Power BI project with fictional fixtures. Open [`powerbi/GymDashboard.pbip`](../powerbi/GymDashboard.pbip) in Power BI Desktop. On December 15–16, 2026, the Lead Engineer completed synthetic dashboard checks; a December 20 source-to-dashboard campaign supplied the remaining P4 evidence. The [acceptance checklist](definition-of-done.md) records all 33 cases as verified. Desktop observations and offline artifact checks are separate evidence; static checks do not prove dashboard rendering.

The Import-mode report uses only `gold.daily_exercise_progression`, `gold.workout_duration`, and `gold.publication_state` under the existing environment-specific read-only reporting role. The public project defaults to synthetic data; the owner maintains the live-data dashboard in a separate private copy. The [reporting access guide](power-bi-reporting-access.md) describes approved connections and the earlier owner-verified import. Do not broaden database permissions or use Power BI Service for this issue.

## Open and verify the project

Use Power BI Desktop with the synthetic defaults first, without connecting to PostgreSQL or opening private data:

1. Open `powerbi/GymDashboard.pbip`. Enable Power BI Project save and enhanced report format if your Desktop version requires the preview settings; restart Desktop if prompted. Wait for the model to load and refresh if prompted.
2. Confirm the exercise, week and period selectors allow one selection and that the line chart retains its `Metrics[Reps]` **Detail** label. At normal report size, check that every required label is actually visible without hovering; Power BI may suppress labels. A tooltip alone does not satisfy P3 or P5. If the Desktop version cannot expose the required detail label reliably, stop and report that limitation.
3. Run the synthetic checks below and record actual outcomes. Do not treat the project as verified merely because it opens, or save real-data reports into the tracked project.

Review the [Power BI project report format](https://learn.microsoft.com/en-us/power-bi/developer/projects/projects-report), [enhanced report format](https://learn.microsoft.com/en-us/power-bi/developer/embedded/projects-enhanced-report-format) and [native detail-label documentation](https://learn.microsoft.com/en-us/power-bi/visuals/power-bi-visualizations-format-visual) for the installed Desktop version. A JSON shape check alone cannot establish that the report opens.

## Synthetic reproduction

The model defaults to `DataMode = "Synthetic"`, using an embedded fictional baseline without a fixture path, database or private configuration. To inspect another snapshot, use **Transform data → Edit parameters**, set `DataMode` to `SyntheticFiles`, and set `FixtureDirectory` to the absolute local path of `tests/fixtures/powerbi/baseline/`, `corrected/`, or `checkbox_only/`. Apply the changes and refresh. This mode reads `daily_exercise_progression.csv`, `workout_duration.csv`, and `publication_state.csv` from that directory. Do not put actual records into these fixtures. If Desktop asks for file access, authorize only the synthetic path. Do not share screenshots with real records or identifiers.

The `baseline` snapshot uses 100 kg × 5 and publication time `2026-01-07 01:00:00 UTC`; `corrected` uses 90 kg × 5 and `02:00:00 UTC`. The `checkbox_only` snapshot is identical to `corrected`, including the publication timestamp, to exercise an unchanged dashboard. The file `tests/fixtures/powerbi/session_evidence.csv` independently lists the P2 boundary instants and competing P3/P5 session inputs. Rows marked with `relative_day` in the imported CSVs are shifted to the current Philippine week at refresh for convenient chart inspection. Consequently, the shifted chart dates must not be treated as evidence that the fixed source instants were converted by the pipeline; verify that separately.

For static artifact checks from the verified repository root, with the existing project virtual environment and pytest available, run in PowerShell:

```powershell
.\.venv\Scripts\python.exe -B -m pytest -p no:cacheprovider tests/test_powerbi_artifacts.py -q
```

These offline checks inspect authored artifacts and fictional fixtures; they do not launch Desktop or execute acceptance cases.

For an authorized PostgreSQL connection, use a separate private copy, set `DataMode` to `PostgreSQL`, set `DatabaseServer` and `DatabaseName` for the selected environment, and use the corresponding restricted reporting identity as described in the [access guide](power-bi-reporting-access.md). Supply credentials only through Desktop's protected authentication prompt, never in model definitions or commands. Use **Home → Refresh** after a successful Gold publication. Imported data remains in the local report and its caches: keep any real-data report in a suitably protected, Git-ignored location, never commit it, and inspect the working-tree scope before sharing. The `.pbi/` project cache and local settings are ignored by Git. Local Windows permissions and the limits of the approved local connection still apply.

For an optional current-user Windows desktop shortcut, preview with `powershell -NoProfile -ExecutionPolicy Bypass -File scripts/create_dashboard_shortcut.ps1 -ReportPath <absolute-report-path>` from the repository root, replacing the placeholder with a quoted local PBIP or PBIX path. The execution-policy option applies only to that PowerShell process. After reviewing the target, add `-Create`. The utility refuses an unrelated existing `Workout Dashboard.lnk` and does not run pipeline commands. It does not refresh the report: choose **Home → Refresh** to import the latest successful Gold publication. Keep private report paths outside shared documentation.

On December 23, 2026, the owner created the shortcut and independently inspected its target, working directory and absence of extra arguments. The private Power BI project opened through it and displayed historical progression and weekly duration; the estimated daily duration was independently reconciled. The owner saved and closed the dashboard, reopened it through the shortcut and manually refreshed it without reported errors. This owner-observed Desktop evidence is distinct from automated tests and does not establish automatic refresh or live scheduled pipeline activation.

The publication card displays the successful **Gold publication** timestamp in UTC, not the Power BI refresh time. The initial PostgreSQL import loaded 788 progression rows and 111 duration rows, but the publication timestamp failed. PostgreSQL-side UTC conversion resolved the timestamp error. A fresh private copy of the final corrected project subsequently imported PostgreSQL data and reproduced the earlier chart results. The query checks the column type and converts the value to explicitly offset UTC text before parsing; Desktop may ask for native-query approval. Synthetic timestamps must also carry an explicit offset or `Z`. Null, incompatible, or timezone-free values are rejected rather than silently assigned UTC.

## Intended behavior and limitations

- The exercise lookup uses the stable `exercise_id` from the daily view. Unique names appear without a suffix. Duplicate names use a short identifier suffix, with a namesake-scoped ordinal only if suffixes collide; the full identifier is not displayed. If a generated label matches a literal exercise name, it gains a further numeric suffix to keep both selectable. Adding unrelated names does not renumber existing labels, although a new literal name that collides with a generated label requires that generated label to change. The approved objects do not contain a complete exercise catalog: an exercise that has never produced a qualifying daily point cannot appear in this selector. An exercise with a historical point but no point in the selected week can show the empty state. Confirm any wider selector requirement with the owner rather than granting access to additional data.
- Weeks start on Monday in Philippine time (UTC+08:00). **Current week** is the saved selector choice and calculates the week dynamically when the measure is evaluated; clearing the selector also falls back to the current week. The list is ordered with that choice first, then the dated current week, historical weeks newest first, and future weeks earliest first. The order is calculated at model refresh. Selecting a historical week overrides the default. A historical selection saved in Desktop persists: choose **Current week** before saving, or clear the selection to restore the fallback. The fixture's relative dates are anchored when imported. Reopen and refresh around a Philippine week boundary to verify actual Desktop behavior rather than assuming an already-open idle report updates continuously.
- The progression chart uses the daily view's winning weight and its corresponding reps. It does not independently select the maximum reps or recompute the Gold winner. The duration bar chart uses separate session labels with ordinals, shows minutes, and limits values to `VALID` sessions in the selected week. Ordinals can change when sessions are added and are not identity keys. The approved duration object does not identify exercises, so the duration display is for all qualifying sessions in that week; the exercise slicer must not be represented as filtering it.
- With one exercise selected and no qualifying points for the week, the intended message is **No qualifying sessions for this exercise this week.** Missing measurements are not zero. Selection prompts are distinct from this empty state.
- The Lead Engineer enabled native search on both dropdowns and restored **Current week** in Desktop. The saved definitions retain those settings, single selection, and no exercise selection; choose an exercise after opening the report. See [Microsoft's slicer search instructions](https://learn.microsoft.com/en-us/power-bi/visuals/power-bi-visualization-slicer-visual#search-in-slicers).
- Issue #30 adds a progression period selector: **Weekly** (the default), **Monthly**, **3 months**, **6 months**, **All time**, and **Latest exercise week**. Monthly periods begin at the first day of the respective calendar month and end on the current Philippine date. The explicit latest-week choice finds the most recent qualifying week for the selected exercise identity; an empty current week does not automatically select history. The progression range card identifies the effective range, while the separate week selector and duration-week card continue to govern the duration chart and daily average.
- The weekly daily-average KPI sums seconds from valid, dated sessions and divides by distinct valid training dates and then by 60. Multiple sessions on one date share one divisor; rest days, invalid durations, undated sessions and missing duration values are excluded. A week with no qualifying sessions shows N/A. The calculation does not filter by exercise or progression period.

## Issue #30 synthetic Desktop verification

The Lead Engineer verified the Issue #30 controls in Desktop using the December 18, 2026 synthetic scenario. Weekly was the saved default; Monthly, 3 months, 6 months and All time showed respectively 4, 5, 6 and 10 progression points. The owner observed explicit latest-exercise-week navigation, duration filter independence, estimated daily duration values of 60 min, 60.50 min and N/A, a genuine zero-weight point, chronological year-aware date labels, and complete reporting ranges and status messages. These are owner-observed Desktop results; static definitions and simulated Python calculations do not execute DAX or establish rendering.

For reproduction, open and refresh the synthetic project. On a simulated Philippine reference date of December 18, 2026, the independently specified ranges are December 14–20 for Weekly, December 1–18 for Monthly, October 1–December 18 for 3 months, and July 1–December 18 for 6 months. All time includes all qualifying dated history. Check actual current-date ranges in Desktop, including a month/year and Sunday/Monday boundary. Dense All-time charts may suppress some data labels; the observed results do not guarantee every paired-reps label is visible in a dense chart.

Set `DataMode` to `SyntheticFiles` and choose the public `tests/fixtures/powerbi/enhancements/` snapshot, then refresh. Select same-name exercise identities in turn and choose **Latest exercise week**; each must resolve using its own identity. Return to Weekly and an empty current week to confirm no silent historical fallback. Check the snapshot's genuine zero-weight synthetic point remains visible. Change exercise and progression selections while keeping the duration week fixed: the duration chart and average must remain unchanged. The snapshot includes 40- and 30-minute sessions on one date and a 50-minute session on another; verify a 60-minute daily average and that its invalid session does not contribute. Select a week with no valid sessions to check N/A. Undated-session exclusion requires a separate synthetic check. Refresh and recheck.

For the December 18, 2026 reference date, the snapshot also has fixed qualifying points in December, November, August and the prior December for the same fictional exercise. Monthly should include the December point, 3 months should additionally include November, 6 months should additionally include August, and All time should include the prior year. These fixed dates do not move with the current date; recompute expected membership when running later. Confirm year-aware labels and chronological order, the visible Weekly selection after reopening, complete card text and the exact KPI heading and value when reproducing the checks.

For P4, `tests/fixtures/powerbi/p4-incomplete-sets.json` describes fictional incomplete source sets. The earlier manually authored dashboard snapshot alone did not establish source-to-dashboard lineage; the owner subsequently verified that lineage using the dedicated campaign below.

The dedicated `tests/test_p4_campaign.py` campaign reuses the Gold campaign fixtures without changing E11. On December 20, 2026, the Lead Engineer ran the synthetic integration campaign: **1 passed in 2.09 seconds**. Two sessions shared one fictional exercise identity: an earlier 60 kg × 8 measurement and a later session with 70 kg without reps and 8 reps without weight. Bronze, Silver and Gold assertions passed. The same publication exported one progression row, two duration rows and one publication-state row; input, inventory and CSV hashes and the session-to-week mapping were independently verified.

In Desktop, the owner observed 60 kg × 8 for November 30–December 6 and, for December 7–13, an empty progression chart with the exact approved no-data message and no fabricated zero point. The matching publication timestamp was **2026-12-20 07:31:48 UTC**. Guarded inventory-based cleanup committed, and independent restricted-runtime post-commit checks confirmed all 12 tables empty. This evidence verifies P4 without claiming production readiness.

Separately, the December 20 offline verification reported **77 passed, 1 skipped** for the focused P4 and Power BI artifact suite and **946 passed, 260 skipped** for the full suite, with all six database opt-ins disabled. These offline checks do not execute the database campaign or establish Desktop rendering; their counts must not be combined with the separate P4 integration result above.

### Proposed owner-only P4 campaign

Before running, obtain owner authorization for test-database writes and cleanup. Stop parallel writers, verify the V2 repository and branch, verify `gym_v2_test` and the test pipeline and Gold runtime identities, and confirm the twelve persisted Bronze, Silver and Gold tables are empty. Configure protected test runtime authentication separately; do not print credentials or password-file contents. The existing [Gold campaign prerequisites and guarded cleanup](gold-publication.md#proposed-synthetic-verification) apply. The pre-existing `data/private/` directory must be a real, Git-ignored directory. The campaign refuses an existing output directory and creates no automatic cleanup.

From the verified repository root in Git Bash, with shell tracing disabled, the following is a proposed future execution (not a recorded result):

```bash
set +x
campaign_id="$(.venv/Scripts/python.exe -B -c 'import uuid; print(uuid.uuid4())')"
campaign_id="${campaign_id%$'\r'}"
repo_windows="$(pwd -W)"
repo_windows="${repo_windows%$'\r'}"
temp_windows="$(.venv/Scripts/python.exe -B -c 'import tempfile; print(tempfile.gettempdir())')"
temp_windows="${temp_windows%$'\r'}"
if [[ "$campaign_id$repo_windows$temp_windows" == *$'\r'* ]]; then printf '%s\n' 'Unexpected carriage return; stop.' >&2; exit 1; fi
export GYM_V2_GOLD_TEST_INVENTORY="$temp_windows/gym-v2-p4-$campaign_id.jsonl"
export GYM_V2_P4_EXPORT_DIR="$repo_windows/data/private/p4-$campaign_id"
GYM_V2_RUN_POSTGRES_TESTS=1 GYM_V2_RUN_GOLD_TESTS=1 GYM_V2_RUN_P4_TESTS=1 \
GYM_V2_RUN_SILVER_TESTS=0 GYM_V2_RUN_REPORTING_TESTS=0 GYM_V2_RUN_REPORTING_WRITE_PROBES=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider \
  tests/test_p4_campaign.py::test_p4_source_to_dashboard_snapshot -q
```

Retain the inventory and export directory after success, failure or interruption. Before cleanup, independently inspect the synthetic manifest locally: verify the publication source run and the two distinct weeks, recompute the inventory, `input.json` and all three CSV SHA-256 hashes, and compare row counts. The following proposed command checks the local file hashes and counts without printing identifiers:

```bash
.venv/Scripts/python.exe -B - <<'PY'
import csv, hashlib, json, os
from pathlib import Path
directory = Path(os.environ['GYM_V2_P4_EXPORT_DIR'])
manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
assert digest(Path(os.environ['GYM_V2_GOLD_TEST_INVENTORY'])) == manifest['inventory_sha256']
assert digest(directory / 'input.json') == manifest['input']['extraction_sha256']
inventory = [json.loads(line) for line in Path(os.environ['GYM_V2_GOLD_TEST_INVENTORY']).read_text(encoding='utf-8').splitlines()]
assert len(inventory) == 1 and inventory[0]['run_id'] == manifest['source_run_id']
assert manifest['input']['exercise_id'] in inventory[0]['pages']['exercise']
assert {manifest['input']['earlier_session_id'], manifest['input']['later_session_id']} == set(inventory[0]['pages']['workout_log'])
assert {manifest['input']['earlier_entry_id'], manifest['input']['later_entry_id']} == set(inventory[0]['pages']['exercise_entries'])
assert manifest['input']['earlier_week'] != manifest['input']['later_week']
assert set(manifest['files']) == {'daily_exercise_progression.csv', 'workout_duration.csv', 'publication_state.csv'}
for name, expected in manifest['files'].items():
    assert digest(directory / name) == expected['sha256']
    with (directory / name).open(encoding='utf-8', newline='') as handle:
        assert sum(1 for _ in csv.DictReader(handle)) == expected['rows']
print('Synthetic evidence hashes and row counts match.')
PY
```

Do not publish identifiers or inventory contents. Open the public PBIP in Desktop, set `DataMode` to `SyntheticFiles` and `FixtureDirectory` to this export directory, and refresh. Select the fictional exercise, Weekly and the earlier week; verify the 60 kg × 8 result. Select the later week and verify no zero point and the complete P4 message. Record a synthetic-only screenshot and the checked hashes. Follow the existing owner-only inventory-scoped transaction and independent post-commit checks to clean the test database. A future run requires its own execution evidence.

## Acceptance evidence and reproduction

The Lead Engineer reports completing these synthetic Desktop checks on December 15–16, 2026. The earlier [M1 campaign](manual-pipeline-validation.md#case-by-case-evidence) supplies the separate upstream and session-level evidence; the daily view alone cannot prove that two session-level Gold rows were retained. The table describes the scenarios and reproducible evidence, not new execution by this documentation update. For reproduction use only fictional snapshots and the synthetic report, record observations without private data, and do not expand reporting permissions.

| Case | Synthetic scenario and expected result | Independent evidence needed |
| --- | --- | --- |
| N1 | `baseline/` → `corrected/`: a prior accepted 100 kg × 5 measurement is corrected to 90 kg × 5. The current dashboard shows 90 kg × 5 and no 100 kg point. | Compare the synthetic before/after report after refresh; separately verify retained historical measurement upstream. |
| N4 | `corrected/` → `checkbox_only/`: only Completed changes. Gold and the dashboard stay unchanged and no measurement version is created. | Compare the identical Gold snapshots and refreshed report; separately verify the synthetic Completed change and upstream version history. |
| P1 | `baseline/` relative-day rows and historical rows: open on a Philippine Wednesday with no week selected. The current Monday–Sunday week is the default and earlier weeks can be selected. | Record actual local time, cleared slicer, selected-week card and chart; change to an earlier week and reopen/refresh. |
| P2 | `session_evidence.csv` and fixed-date `baseline/` rows: sessions at Philippine Sunday 23:59 and Monday 00:00 belong to different reporting weeks. | Independently verify the synthetic UTC source instants and Gold local dates, then inspect both week selections in Desktop. |
| P3 | `session_evidence.csv` and Friday `baseline/` winner: two sessions, 60 kg × 8 and 60 kg × 10, give one 60 kg point labeled 10 reps without hovering. | Capture the chart at normal size; independently verify Gold retains both separate source sessions. |
| P4 | The dedicated synthetic campaign links incomplete source sets to the empty selected week, with an earlier qualifying point for the same exercise. | Reproduce the campaign and capture the chart and exact message as described above. |
| P5 | `session_evidence.csv` and Saturday `baseline/` winner: two sessions, 62.5 kg × 5 and 60 kg × 10, give one 62.5 kg point labeled 5 reps without hovering. | Capture the chart at normal size; independently verify Gold retains both separate source sessions. |

The owner also observed independently selectable duplicate exercise identities and, with an additional literal-name collision fixture, separate measurements for both exercises. Both slicers have search enabled; **Current week** is the default and historical weeks are ordered newest first. The date axis is categorical and paired reps are visible. These observations are Desktop evidence, separate from the focused static artifact suite (**57 passed**) and offline regression suite (**926 passed, 259 skipped**) reported for this campaign.

For P1, the owner verified that clearing the Week slicer on Wednesday, December 16, 2026 resolved to the December 14–20 Philippine reporting week, and both charts continued to respect that week. Earlier weeks could also be selected. P4's later source-to-dashboard evidence is recorded above. Additional checks of multiple sessions on one date, omission of non-VALID durations, and changes to the publication snapshot remain reproduction instructions unless separately evidenced.

## Troubleshooting

- **Project does not open or field bindings are missing:** record the Desktop version and a sanitized error; do not treat a syntactically valid JSON file as proof of compatibility. Review the project definitions and bindings.
- **Synthetic import fails:** confirm `DataMode`. For `SyntheticFiles`, check the chosen fixture directory, its three CSV filenames and file access. Do not paste a personal path or local file contents into a public issue.
- **Authentication, refresh or permission failure:** check the chosen database, loopback endpoint, matching restricted reporting role and Desktop credentials with the owner. Do not paste credentials, widen privileges, or open private configuration for troubleshooting.
- **Unexpected week or point:** clear slicers, verify the Philippine date, refresh the model, and inspect the synthetic Gold daily row and its paired values. Do not independently aggregate weights and reps or modify Gold rules.
- **Missing labels or empty-state card:** inspect native label settings and the single selections at normal size. A suppressed detail label or blank visual is a remaining acceptance failure, not a reason to mark the case passed.

The private corrected project was opened and refreshed against PostgreSQL as described above; this does not establish second-machine reproduction, automatic refresh, Power BI Service operation or production readiness. Daily automation remains M3 scope. The public synthetic project must remain free of imported private data.
