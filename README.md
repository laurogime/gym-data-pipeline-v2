# Gym Data Pipeline V2

I built this local-first data engineering project to turn workout records in Notion into reliable, historical data for analysis. Notion entries can be edited, corrected or linked incorrectly; a simple export does not explain which measurements remain valid or preserve their history. The pipeline validates and loads those records into PostgreSQL, then presents exercise progression and estimated workout duration in Power BI Desktop.

## Dashboard Preview

![Illustrative workout analytics dashboard mockup with exercise progression and workout duration](docs/assets/workout-analytics-mockup.png)

*Illustrative dashboard mockup using synthetic workout data. The editable Power BI project and its validation fixtures are available in this repository.* The image is a recreated mockup, not a Desktop screenshot or execution evidence.

## System Architecture

```mermaid
flowchart LR
    N[Notion API] --> P[Python extraction<br/>and source validation]
    subgraph DB[PostgreSQL]
        B[Bronze<br/>source records] --> S[Silver<br/>validation and history] --> G[Gold<br/>reporting data]
    end
    P --> B
    G --> R[Restricted read-only<br/>reporting access] --> BI[Power BI Desktop]
```

| Technology | Responsibility |
| --- | --- |
| Notion API | Read workout, exercise and session sources. |
| Python | Validate schemas, extract records and run the data layers. |
| PostgreSQL | Preserve source records, validate history and publish reporting data. |
| Power BI Desktop | Explore progression and estimated duration through manually refreshed imports. |
| pytest | Automated validation, regression testing and synthetic integration checks. |

## Key Engineering Decisions

- **Stable identities:** Notion page and property IDs, schema checks and relation validation protect mappings from display-name changes. Extraction handles record and relation pagination with bounded retries.
- **Traceable changes:** Bronze preserves source observations. Silver keeps measurement versions; checkbox-only edits do not create a measurement version, and an invalid correction does not replace the last accepted measurement.
- **Paired measurements:** Gold uses complete weight–rep pairs from Sets 1 and 2. The daily view selects one winning session result per exercise and local day while keeping its paired reps; session-level Gold rows remain separate.
- **Trustworthy reporting:** Duration uses entry timestamps and quality classifications. Gold publication is transactional, and a restricted read-only role exposes approved reporting objects to Power BI.

## Data Quality and Validation

The [acceptance checklist](docs/definition-of-done.md) records **33 of 33 cases verified**. The December 20, 2026 offline checks reported **77 passed, 1 skipped** for the focused P4 and Power BI artifact suite and **946 passed, 260 skipped** for the full suite, with all six database opt-ins disabled. Static artifact checks and simulated calculations do not execute Power BI.

A separate synthetic PostgreSQL P4 campaign reported **1 passed in 2.09 seconds** and linked incomplete source sets to the Desktop empty state. Guarded inventory-based cleanup committed; independent restricted-runtime checks confirmed all 12 persisted test tables empty. The [dashboard guide](docs/power-bi-dashboard.md) records the owner-observed Desktop results and campaign details.

The owner also reported live schema verification, source and historical reconciliation, and restoration of a backup into an isolated database. Notion pagination is not an atomic snapshot; inaccessible or deleted pages are outside that reconciliation. Some historical executions lack captured working-tree hashes, and security verification has documented limits. See [manual validation](docs/manual-pipeline-validation.md), [Gold publication](docs/gold-publication.md) and [reporting access](docs/power-bi-reporting-access.md) for evidence and qualifications. Dense All-time charts may suppress labels; second-machine reproduction remains unverified. These results do not establish production readiness.

## Project Milestones

| Milestone | Status |
| --- | --- |
| M1 — Manual Pipeline | Completed |
| M2 — Power BI Dashboard | Completed |
| M3 — Daily Automation | Implemented and enabled |

Daily scheduling is enabled at 06:00 Philippine time with protected Notion authentication, execution locking, operational logging and local notifications. A controlled live run and an on-demand development task run passed independent database verification. Automatic triggering was observed, although a complete uninterrupted time-triggered live execution remains unverified. The final offline suite reported **1,158 passed, 262 skipped**. See the [scheduling guide](docs/pipeline-scheduling.md) for operational evidence and limitations. Power BI Desktop uses Import mode and requires manual refresh after a successful Gold publication. Automatic refresh and unattended recovery are not implemented.

## Getting Started

Open [GymDashboard.pbip](powerbi/GymDashboard.pbip) in Power BI Desktop and refresh the embedded synthetic default. It needs no private workout records, Notion credentials or PostgreSQL connection. Use the [dashboard guide](docs/power-bi-dashboard.md) for fixture selection, setup and troubleshooting; keep real-data reports and caches private.

With the existing project virtual environment and pytest available, run the offline suite from the repository root in Git Bash:

```bash
GYM_V2_RUN_POSTGRES_TESTS=0 GYM_V2_RUN_GOLD_TESTS=0 GYM_V2_RUN_SILVER_TESTS=0 \
GYM_V2_RUN_REPORTING_TESTS=0 GYM_V2_RUN_REPORTING_WRITE_PROBES=0 GYM_V2_RUN_P4_TESTS=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests -q
```

See the [database guide](docs/bronze-database.md) and [manual validation record](docs/manual-pipeline-validation.md) for setup and verification details.

## Technical Documentation

| Purpose | Guides |
| --- | --- |
| Architecture decisions | [Database selection](docs/decisions/adr-001-database-selection.md), [dashboard selection](docs/decisions/dashboard-tool-selection.md) |
| Source integration | [Notion mapping](docs/notion-field-map.md), [schema verification](docs/notion-schema-verification.md), [extraction](docs/notion-workout-extraction.md) |
| Data layers | [Bronze database](docs/bronze-database.md), [Bronze ingestion](docs/bronze-ingestion.md), [Silver](docs/silver-transformation.md), [Gold](docs/gold-publication.md), [orchestration](docs/pipeline-orchestration.md) |
| Reporting and evidence | [Reporting access](docs/power-bi-reporting-access.md), [dashboard](docs/power-bi-dashboard.md), [manual validation](docs/manual-pipeline-validation.md), [acceptance checklist](docs/definition-of-done.md) |
| Project tracking | [Repository](https://github.com/laurogime/gym-data-pipeline-v2), [project board](https://github.com/users/laurogime/projects/3), [issues](https://github.com/laurogime/gym-data-pipeline-v2/issues), [pull requests](https://github.com/laurogime/gym-data-pipeline-v2/pulls) |

## Data Privacy and AI-Assisted Development

Real workout records remain outside the tracked repository; credentials and private configuration are excluded. Public fixtures are fictional or synthetic. A preliminary security review found no confirmed private-data exposure, but cannot guarantee that every possible disclosure has been excluded.

AI assists with planning, coding and documentation. I remain responsible for engineering decisions, reviewing generated code, independently verifying results and approving changes. AI-generated output is not automatically considered correct or verified.
