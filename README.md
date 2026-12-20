# Gym Data Pipeline V2

Gym Data Pipeline V2 is a local-first Data Engineering project that transforms workout records from Notion into structured datasets for analysis in Power BI.

The project focuses on reliable data ingestion, historical data preservation, validation, reproducibility, and automated reporting.

**Architecture:** Notion → Python → PostgreSQL → Power BI

## Project status

**Current phase: M2 — Power BI Reporting**

### Implemented

- Read-only Notion API schema verification for three data sources: Exercise Entries, Workout Log, and Exercise.
- Property-ID-based field mapping and schema validation.
- Python workout extractor with record and relation pagination, bounded retries, and integrity checks.
- PostgreSQL Bronze ingestion and Silver validation with measurement-version history.
- Gold progression and workout-duration tables, a daily progression view, and a transactional publication controller.
- Environment-specific, read-only PostgreSQL reporting roles for the approved Gold reporting objects.
- Automated synthetic testing and reproducible documentation.
- GitHub Issues, pull requests, and engineering review workflow.

**Verification:** Live Notion schema verification succeeded. The Lead Engineer reported an authorized live Bronze ingestion and reconciliation of extraction and persistence counts for all three sources; those counts do not establish an atomic Notion snapshot. Issue #22 offline regression runs reported **858 passed, 212 skipped in 3.74 seconds** and, most recently, **858 passed, 212 skipped in 3.64 seconds**; all PostgreSQL test opt-ins were disabled for the prior run. A recovered Gold PostgreSQL integration transcript reports **70 passed in 65.80s (0:01:05)**. Recovered owner evidence also reports that repeated setup preserved definitions and data, and records the expected error during a controlled schema drift rejection probe.

The Lead Engineer further verified that the test Gold runtime was denied connection to `gym_v2_dev` specifically because it lacked `CONNECT` privilege (exit code 2). A temporary unauthorized `UPDATE` grant succeeded in an uncommitted transaction; the Gold validator rejected it with `ERROR: Existing Gold grants are incompatible.`, rollback succeeded, and the privilege was confirmed absent. Bronze, Silver, and Gold schema validators also succeeded without incompatibility errors, and temporary schema-verification objects were removed. This confirms current schema consistency; exact historical before-and-after restoration evidence remains unavailable. The Issue #22 executions are not tied to a captured implementation hash; see the Gold guide for details.

For Issue #24, the Lead Engineer reported an authorized manual Notion-to-Gold run, independent source and historical reconciliation, a synthetic acceptance campaign, an unchanged live rerun, and restoration into an isolated local database. A separate final targeted campaign reported **7 passed, 70 deselected in 7.78 seconds**; its inventory-scoped cleanup was independently verified by table counts. The [manual pipeline validation guide](docs/manual-pipeline-validation.md) records the evidence and its limits. Those historical executions are not independently bound to captured working-tree content hashes, and live enumeration does not establish an atomic Notion snapshot or access to deleted or inaccessible pages.

For Issue #26, the Lead Engineer verified synthetic reporting access and restricted permissions, provisioned the development reporting role, and connected Power BI Desktop locally in Import mode to the three approved Gold objects. The [reporting access guide](docs/power-bi-reporting-access.md) records the separate test results, cleanup evidence, shared-instance and local unencrypted-connection limits, and remaining security checks. Connectivity and import do not verify dashboard calculations, visuals, or refresh.

These results cover only the checks described above; implementation alone does not establish complete end-to-end pipeline or dashboard behavior.

### In development

- **M2 — Power BI Dashboard:** The public editable project uses synthetic data by default; the owner keeps the live-data dashboard in a separate private copy. On December 15–16, 2026, the Lead Engineer completed the synthetic dashboard campaign and refreshed a fresh private copy of the corrected project against PostgreSQL. The initial import loaded 788 progression rows and 111 duration rows but failed on the publication timestamp; PostgreSQL-side UTC conversion resolved the error. The corrected private copy reproduced the earlier chart results. Issue #30 adds progression periods, explicit latest-exercise-week navigation and a weekly estimated daily duration KPI. The owner verified these features in Desktop using synthetic data; see the [dashboard guide](docs/power-bi-dashboard.md) for the evidence and limitations.
- **M3 — Daily Automation:** Scheduled execution, dashboard refresh, monitoring, and recovery.

The [acceptance checklist](docs/definition-of-done.md) records **33 of 33 cases verified**. For P4, the Lead Engineer's December 20 synthetic source-to-dashboard campaign reported **1 passed in 2.09 seconds**, followed by verified inventory-based cleanup. The December 20 offline checks reported **77 passed, 1 skipped** for the focused P4 and Power BI suite and **946 passed, 260 skipped** for the full suite; all six database opt-ins were disabled. These offline results are separate from the owner's database and Desktop observations. Dense All-time charts may suppress some data labels, second-machine reproduction remains unverified, and daily automation remains M3 scope. These results do not establish production readiness.

## Public access and data privacy

This repository is **publicly available for technical review, learning, and portfolio evaluation**.

Visitors can inspect the source code, documentation, engineering decisions, GitHub Issues, pull requests, and available test evidence.

Real workout records, API credentials, and private configuration are kept outside the tracked repository. Public configuration examples and automated test fixtures use fictional or synthetic data.

A preliminary security review found no confirmed exposure of private data. This does not constitute a guarantee against every possible disclosure.

**Public resources:**

- [GitHub Repository](https://github.com/laurogime/gym-data-pipeline-v2)
- [Development Project Board](https://github.com/users/laurogime/projects/3)
- [GitHub Issues](https://github.com/laurogime/gym-data-pipeline-v2/issues)
- [Pull Requests](https://github.com/laurogime/gym-data-pipeline-v2/pulls)

## Documentation

- [Database selection — ADR-001](docs/decisions/adr-001-database-selection.md)
- [Dashboard tool selection](docs/decisions/dashboard-tool-selection.md)
- [Notion field mapping](docs/notion-field-map.md)
- [Notion schema verification](docs/notion-schema-verification.md)
- [Notion workout extraction](docs/notion-workout-extraction.md)
- [Bronze ingestion](docs/bronze-ingestion.md)
- [Silver validation and measurement history](docs/silver-transformation.md)
- [Gold publication](docs/gold-publication.md)
- [Power BI reporting access](docs/power-bi-reporting-access.md)
- [Power BI dashboard](docs/power-bi-dashboard.md)
- [Manual pipeline validation](docs/manual-pipeline-validation.md)
- [Definition of Done and acceptance criteria](docs/definition-of-done.md)

## AI-assisted development

AI assists with planning, coding, and related development work. The Lead Engineer remains responsible for engineering decisions, reviewing AI-generated code, independently verifying results, and approving changes. AI-generated output is not automatically considered correct or verified.
