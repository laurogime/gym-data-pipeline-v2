# Gym Data Pipeline V2

Gym Data Pipeline V2 is a local-first Data Engineering project that transforms workout records from Notion into structured datasets for analysis in Power BI.

The project focuses on reliable data ingestion, historical data preservation, validation, reproducibility, and automated reporting.

**Architecture:** Notion → Python → PostgreSQL → Power BI

## Project status

**Current phase: M1 — Manual Pipeline Development**

### Implemented

- Read-only Notion API schema verification for three data sources: Exercise Entries, Workout Log, and Exercise.
- Property-ID-based field mapping and schema validation.
- Python workout extractor with record and relation pagination, bounded retries, and integrity checks.
- Automated synthetic testing and reproducible documentation.
- GitHub Issues, pull requests, and engineering review workflow.

**Verification:** 739 automated tests reported passing locally. Live Notion schema verification also succeeded.

These results validate the implemented components within their tested scope, not the complete end-to-end pipeline.

### In development

- **M1 — Manual Pipeline:** PostgreSQL storage, transformations, measurement history, and end-to-end validation.
- **M2 — Power BI Dashboard:** Exercise progression, workout duration, weekly reporting, and manual refresh.
- **M3 — Daily Automation:** Scheduled execution, dashboard refresh, monitoring, and recovery.

Live workout extraction has not been executed. All 33 pipeline acceptance cases remain **Not run**.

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
- [Definition of Done and acceptance criteria](docs/definition-of-done.md)

## AI-assisted development

AI assists with planning, coding, and related development work. The Lead Engineer remains responsible for engineering decisions, reviewing AI-generated code, independently verifying results, and approving changes. AI-generated output is not automatically considered correct or verified.