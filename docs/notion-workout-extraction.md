# Read-only Notion workout extraction

The Issue #10 extractor retrieves accessible Exercise Entries, Workout Log, and
Exercise records for future ingestion. It preserves source values, including
Set 3, null measurements, incomplete weight/repetition pairs, and checkbox values.
It performs no Gold calculations, cleaning, history comparisons, database loading,
or Notion writes. At the time of this extractor's verification, all 33 pipeline
acceptance cases were **Not run**. See the [current verification record](manual-pipeline-validation.md)
for later evidence.

## Interface and setup

Use the Python/pytest setup in the [schema verification guide](notion-schema-verification.md)
and the existing [fictional configuration format](../config/notion-schema.example.json).
The module has one public extraction entry point:

```python
from scripts.extract_notion_workouts import ExtractionError, extract_workouts

# configuration is an already-loaded dictionary in the Issue #7 format.
# Call only after the owner approves live extraction and supplies NOTION_TOKEN.
try:
    result = extract_workouts(configuration)
except ExtractionError as error:
    # The error message is safe; never dump local variables or partial payloads.
    print(str(error))
```

Importing the module makes no requests. There is no extraction CLI or built-in
persistence. `load_configuration(Path)` from `scripts.verify_notion_schema` remains
available to a future approved caller; no configuration path is inferred. Credentials
come only from `NOTION_TOKEN`, never from JSON or `.env` files. Live extraction of
private workout records requires separate owner approval and was not executed here.

## Integrity and requests

Issue #7 configuration preflight and complete live schema verification run before
any record query. Fields are matched by opaque property IDs, never display names.
Every record retains its page ID, source timestamps, parent, and mapped values.
Supplied archive/trash flags are retained without inventing defaults.

The shared standard-library HTTP helper fixes the host to `api.notion.com`, uses
API version `2026-03-11`, refuses redirects, caps each response at 1 MiB, and sets
a 30-second socket timeout. Only these read operations are allowed:

- GET data-source metadata.
- POST `/v1/data_sources/{id}/query`, with `page_size=100`, `archive_status=all`,
  and an optional cursor. This POST queries records without modifying Notion.
- GET page-property items, with cursor pagination, for expanded relations and
  all mapped titles. Titles can omit mentions without an inline completeness flag.

Property pagination starts from the beginning and checks its inline prefix.
Duplicate page/property IDs, duplicate relation references, repeated cursors,
malformed responses, and incomplete query status fail closed. Missing numeric
values represented by `null` are retained; missing property/value keys fail instead
of being guessed. Unresolved related-page IDs are retained for later processing.

Extractor requests allow four attempts for HTTP 429/500/502/503/504/529 and transport
failures. A usable `Retry-After` number/date up to 60 seconds is honored; a longer
wait fails rather than retrying early. Otherwise delays are 1, 2, and 4 seconds.
An explicit blocked-access 429 is permanent. Issue #7's verifier remains
single-attempt by default. No new dependencies were added.

## Result structure and fictional example

`result["sources"]` contains all three sources, each with its configured
`database_id`, `data_source_id`, and a `records` list. Each record has `page_id`,
`created_time`, `last_edited_time`, `parent`, optional supplied archive/trash flags,
and `properties`. Mapped fields contain `id`, `type`, and the copied raw JSON `value`.
Titles retain rich-text objects; relations retain complete related-page ID objects.

This abbreviated example shows one fictional configured field and its output.
Other required fields and sources are omitted for readability:

```json
{
  "input_field": {"set_3_weight": {"id": "fake-w3", "type": "number"}},
  "source_property": {"id": "fake-w3", "type": "number", "number": 72.5},
  "output_field": {"set_3_weight": {"id": "fake-w3", "type": "number", "value": 72.5}}
}
```

A record also retains its source identity, for example:

```json
{
  "page_id": "30000000-0000-4000-8000-000000000001",
  "created_time": "2026-01-02T03:04:05.000Z",
  "last_edited_time": "2026-01-02T03:14:05.000Z",
  "parent": {"type": "data_source_id", "data_source_id": "10000000-0000-4000-8000-000000000001"},
  "properties": {"set_1_reps": {"id": "fake-n1", "type": "number", "value": null}}
}
```

## Offline tests and limitations

From the verified repository root:

```text
.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/test_extract_notion_workouts.py tests/test_verify_notion_schema.py -q
```

Tests use synthetic configuration, mocked credentials/responses, and mocked waits.
They do not establish live access. Failure raises a safe `ExtractionError`; no
partial extraction is returned, printed, or written to disk. Treat a successful
in-memory result as private and control any downstream persistence separately.

Only accessible records are returned; Trash and inaccessible records are outside
query coverage. Notion queries capped at 10,000 matching records are rejected as
incomplete; query partitioning is not implemented. A 10,000-response safety limit
also bounds each pagination loop. Responses over 1 MiB fail without partial success.
Large complete results still consume memory.

Pagination is not an atomic snapshot. Duplicate/prefix checks catch some concurrent
changes, but cannot prove the absence of edits, deletions, or permission changes
during extraction. No deletion reconciliation or relation resolution is attempted.

API references: [data-source queries](https://developers.notion.com/reference/query-a-data-source),
[property-item retrieval](https://developers.notion.com/reference/retrieve-a-page-property),
[property values](https://developers.notion.com/reference/page-property-values),
and [request limits](https://developers.notion.com/reference/request-limits).
