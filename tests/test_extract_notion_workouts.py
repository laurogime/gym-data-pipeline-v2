"""Independent synthetic extraction and transport tests; no credentials or live I/O."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from scripts import extract_notion_workouts as extractor
from scripts import ingest_bronze as loader


# These field expectations come from the approved task, not implementation constants.
FIELDS = {
    "exercise_entries": [
        ("workout_log", "rLog", "relation"), ("exercise", "r%3AEx", "relation"),
        ("set_1_weight", "w1", "number"), ("set_1_reps", "n1", "number"),
        ("set_2_weight", "w2", "number"), ("set_2_reps", "n2", "number"),
        ("set_3_weight", "w3", "number"), ("set_3_reps", "n3", "number"),
        ("created_time", "ct", "created_time"), ("completed", "cb", "checkbox"),
        ("treadmill_km", "km", "number"),
    ],
    "workout_log": [("session_name", "title", "title"), ("created_time", "ct", "created_time")],
    "exercise": [("exercise_name", "title", "title")],
}
SOURCE_IDS = {
    "exercise_entries": "10000000-0000-4000-8000-000000000001",
    "workout_log": "10000000-0000-4000-8000-000000000002",
    "exercise": "10000000-0000-4000-8000-000000000003",
}
DATABASE_IDS = {
    "exercise_entries": "20000000-0000-4000-8000-000000000001",
    "workout_log": "20000000-0000-4000-8000-000000000002",
    "exercise": "20000000-0000-4000-8000-000000000003",
}
PAGE_IDS = {
    "exercise_entries": "30000000-0000-4000-8000-000000000001",
    "workout_log": "30000000-0000-4000-8000-000000000002",
    "exercise": "30000000-0000-4000-8000-000000000003",
}
STAMP = "2026-01-02T03:04:05.000Z"
EDITED = "2026-01-02T03:14:05.000Z"


def text_value(content):
    """Make fictional rich text with annotations that must survive extraction unchanged."""
    return {"type": "text", "text": {"content": content}, "plain_text": content,
            "annotations": {"bold": True}, "href": None}


def envelope(results, cursor=None, has_more=False):
    """Build an independent API list response with explicit termination semantics."""
    return {"object": "list", "results": results, "has_more": has_more, "next_cursor": cursor}


def property_items(property_id, property_type, values):
    """Build a full property-item batch independently from the extractor's output."""
    return envelope([
        {"object": "property_item", "id": property_id, "type": property_type, property_type: value}
        for value in values
    ])


@pytest.fixture
def source_data():
    """Return fresh complete configuration, schemas, pages, and separately specified values."""
    values = {
        "exercise_entries": {
            "workout_log": [{"id": PAGE_IDS["workout_log"]}],
            "exercise": [{"id": PAGE_IDS["exercise"]}],
            "set_1_weight": 60.5, "set_1_reps": None,
            "set_2_weight": None, "set_2_reps": 8,
            "set_3_weight": 72.5, "set_3_reps": 4,
            "created_time": STAMP, "completed": False, "treadmill_km": None,
        },
        "workout_log": {"session_name": [text_value("Fictional session")], "created_time": STAMP},
        "exercise": {"exercise_name": [text_value("Fictional press")]},
    }
    config = {"sources": {}}
    schemas = {}
    pages = {}
    for source, fields in FIELDS.items():
        config["sources"][source] = {
            "database_id": DATABASE_IDS[source], "data_source_id": SOURCE_IDS[source],
            "properties": {field: {"id": pid, "type": kind} for field, pid, kind in fields},
        }
        schema_properties = {}
        page_properties = {}
        for field, pid, kind in fields:
            display = f"  🏋️ fictional_private_{field}  "
            schema_properties[display] = {"id": pid, "type": kind}
            page_properties[display] = {"id": pid, "type": kind, kind: deepcopy(values[source][field])}
            if kind == "relation":
                schema_properties[display]["relation"] = {"data_source_id": SOURCE_IDS[field]}
                page_properties[display]["has_more"] = False
        schemas[source] = {
            "object": "data_source", "id": SOURCE_IDS[source],
            "parent": {"type": "database_id", "database_id": DATABASE_IDS[source]},
            "properties": schema_properties,
        }
        pages[source] = {
            "object": "page", "id": PAGE_IDS[source], "created_time": STAMP,
            "last_edited_time": EDITED,
            "parent": {"type": "data_source_id", "data_source_id": SOURCE_IDS[source]},
            "is_archived": False, "in_trash": False, "properties": page_properties,
        }
    return {"config": config, "schemas": schemas, "pages": pages, "values": values}


@pytest.fixture
def service(source_data, monkeypatch):
    """Route only expected fake API requests; preserve real preflight and schema validators."""
    state = source_data
    state["calls"] = []
    state["queries"] = {source: [(None, envelope([page]))] for source, page in state["pages"].items()}
    state["properties"] = {}
    for source, fields in FIELDS.items():
        for field, pid, kind in fields:
            if kind == "title":
                state["properties"][(PAGE_IDS[source], pid)] = [
                    (None, property_items(pid, kind, state["values"][source][field]))
                ]

    def blocked(*args, **kwargs):
        """Fail before a real network connection or a private file could be accessed."""
        pytest.fail("Unexpected real network or file access.")

    def request(method, path, body=None, *, retry=False):
        """Serve a queued payload only after checking method, cursor, host-independent path, and body."""
        state["calls"].append((method, path, deepcopy(body), retry))
        assert retry is True
        parts = urlsplit(path)
        segments = parts.path.split("/")
        if method == "GET" and segments[1:3] == ["v1", "data_sources"]:
            assert body is None and not parts.query
            source = next(source for source, sid in SOURCE_IDS.items() if segments[3] == sid)
            return state["schemas"][source]
        if method == "POST":
            assert segments[1:3] == ["v1", "data_sources"] and segments[4:] == ["query"]
            source = next(source for source, sid in SOURCE_IDS.items() if segments[3] == sid)
            cursor, response = state["queries"][source].pop(0)
            expected = {"page_size": 100, "archive_status": "all"}
            if cursor is not None:
                expected["start_cursor"] = cursor
            assert body == expected
        else:
            assert method == "GET" and body is None
            assert segments[1:3] == ["v1", "pages"] and segments[4] == "properties" and len(segments) == 6
            cursor, response = state["properties"][(segments[3], segments[5])].pop(0)
            expected = {"page_size": ["100"]}
            if cursor is not None:
                expected["start_cursor"] = [cursor]
            assert parse_qs(parts.query) == expected
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(extractor.schema, "request_json", request)
    monkeypatch.setattr(extractor.schema.os, "environ", {})
    monkeypatch.setattr(extractor.schema.http.client, "HTTPSConnection", blocked)
    return state


def prop(page, field):
    """Select a synthetic field by its deliberately unusual display key for test mutations only."""
    return page["properties"][f"  🏋️ fictional_private_{field}  "]


def expect_failure(service, category, capsys):
    """Require a safe extraction exception, unchanged inputs, no console output, and no result."""
    snapshot = deepcopy((service["config"], service["schemas"], service["pages"]))
    with pytest.raises(extractor.ExtractionError, match=category) as caught:
        extractor.extract_workouts(service["config"])
    assert (service["config"], service["schemas"], service["pages"]) == snapshot
    message = str(caught.value)
    for secret in ("fictional_private", "secret_token", "rLog", "r%3AEx", STAMP, *SOURCE_IDS.values(), *PAGE_IDS.values()):
        assert secret not in message
    output = capsys.readouterr()
    assert output.out == output.err == ""


def test_normal_preserves_every_mapped_value_and_incomplete_sets(service, capsys):
    """Assert the complete public output contract, including Set 3, nulls, rich text, and metadata."""
    snapshot = deepcopy((service["config"], service["schemas"], service["pages"]))
    result = extractor.extract_workouts(service["config"])
    expected = {"sources": {}}
    for source, fields in FIELDS.items():
        expected["sources"][source] = {
            "database_id": DATABASE_IDS[source], "data_source_id": SOURCE_IDS[source],
            "records": [{
                "page_id": PAGE_IDS[source], "created_time": STAMP, "last_edited_time": EDITED,
                "parent": {"type": "data_source_id", "data_source_id": SOURCE_IDS[source]},
                "is_archived": False, "in_trash": False,
                "properties": {field: {"id": pid, "type": kind, "value": deepcopy(service["values"][source][field])}
                               for field, pid, kind in fields},
            }],
        }
    assert result == expected
    assert (service["config"], service["schemas"], service["pages"]) == snapshot
    assert capsys.readouterr().out == ""
    assert all(not queue for queue in service["queries"].values())
    assert all(not queue for queue in service["properties"].values())


def test_empty_sources_return_complete_empty_collections(service):
    """An empty API list is a valid complete result, without invented records or titles."""
    service["queries"] = {source: [(None, envelope([]))] for source in FIELDS}
    result = extractor.extract_workouts(service["config"])
    assert set(result["sources"]) == {"exercise_entries", "workout_log", "exercise"}
    assert all(source["records"] == [] for source in result["sources"].values())


@pytest.mark.parametrize("timestamp_kind", ["page_metadata", "mapped_property"])
@pytest.mark.parametrize("invalid_indices", [(0, 1), (1, 0), (1,)], ids=["d1-first", "d1-reversed", "d2"])
def test_required_entry_timestamps_stop_extraction_before_persistence(
    service, monkeypatch, capsys, timestamp_kind, invalid_indices
):
    """D1/D2 reject either missing page metadata or a null mapped creation time."""
    first = deepcopy(service["pages"]["exercise_entries"])
    second = deepcopy(first)
    second["id"] = "30000000-0000-4000-8000-000000000004"
    entries = [first, second]
    for index in invalid_indices:
        if timestamp_kind == "page_metadata":
            del entries[index]["created_time"]
        else:
            prop(entries[index], "created_time")["created_time"] = None
    # Reverse D1 to exercise validation with the two malformed entries reordered.
    if invalid_indices == (1, 0):
        entries.reverse()
    service["queries"]["exercise_entries"] = [(None, envelope(entries))]
    queries = deepcopy(service["queries"])
    properties = deepcopy(service["properties"])

    with pytest.raises(extractor.ExtractionError, match=r"^Missing or malformed source timestamp\.$"):
        extractor.extract_workouts(service["config"])
    assert capsys.readouterr().out == ""

    # Repeat through the real ingestion boundary with the same fake HTTP queues.
    service["queries"] = queries
    service["properties"] = properties
    persist = Mock()
    connect = Mock()
    actual_extract = extractor.extract_workouts
    timestamp_errors = []

    def observe_extract(configuration):
        """Record the safe extraction error before ingestion wraps it."""
        try:
            return actual_extract(configuration)
        except extractor.ExtractionError as error:
            timestamp_errors.append(str(error))
            raise

    monkeypatch.setattr(loader.extractor, "extract_workouts", observe_extract)
    monkeypatch.setattr(loader, "persist_run", persist)
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.LoaderError, match=r"^Ingestion failed safely\.$"):
        loader.ingest(service["config"], "dev", allow_live_extraction=True)
    assert timestamp_errors == ["Missing or malformed source timestamp."]
    persist.assert_not_called()
    connect.assert_not_called()
    assert capsys.readouterr().out == ""


def test_valid_entry_timestamps_reach_mocked_persistence(service, monkeypatch):
    """Valid two-entry input reaches persistence, proving the rejection fixture is usable."""
    first = deepcopy(service["pages"]["exercise_entries"])
    second = deepcopy(first)
    second["id"] = "30000000-0000-4000-8000-000000000004"
    service["queries"]["exercise_entries"] = [(None, envelope([first, second]))]
    persist = Mock(return_value=(False, 1))
    connect = Mock()
    monkeypatch.setattr(loader, "persist_run", persist)
    monkeypatch.setattr(loader, "connect_database", connect)
    result = loader.ingest(service["config"], "dev", allow_live_extraction=True)
    assert result["status"] == "success"
    assert result["record_count"] == 4
    persist.assert_called_once()
    connect.assert_not_called()


def test_multiple_query_pages_preserve_all_records_exactly_once(service):
    """Follow explicit cursors with unchanged query parameters, without deduplicating source history."""
    second = deepcopy(service["pages"]["exercise_entries"])
    second["id"] = "30000000-0000-4000-8000-000000000004"
    prop(second, "set_1_weight")["number"] = 62.5
    service["queries"]["exercise_entries"] = [
        (None, envelope([service["pages"]["exercise_entries"]], "record-next", True)),
        ("record-next", envelope([second])),
    ]
    records = extractor.extract_workouts(service["config"])["sources"]["exercise_entries"]["records"]
    assert [record["page_id"] for record in records] == [PAGE_IDS["exercise_entries"], second["id"]]
    assert [record["properties"]["set_1_weight"]["value"] for record in records] == [60.5, 62.5]


def test_relation_pagination_replaces_inline_prefix_with_complete_values(service):
    """Fetch from the beginning, expand all references, and preserve the encoded property ID once."""
    relation = prop(service["pages"]["exercise_entries"], "exercise")
    relation["has_more"] = True
    extra = {"id": "30000000-0000-4000-8000-000000000005"}
    first = property_items("r%3AEx", "relation", relation["relation"])
    first.update(has_more=True, next_cursor="relation-next")
    service["properties"][(PAGE_IDS["exercise_entries"], "r%3AEx")] = [
        (None, first), ("relation-next", property_items("r%3AEx", "relation", [extra]))
    ]
    result = extractor.extract_workouts(service["config"])
    assert result["sources"]["exercise_entries"]["records"][0]["properties"]["exercise"]["value"] == relation["relation"] + [extra]
    assert any("/properties/r%3AEx?" in path for _, path, _, _ in service["calls"])
    assert all("%253A" not in path for _, path, _, _ in service["calls"])


def test_title_property_pagination_retains_all_rich_text(service):
    """Expand titles too: an inline title lacks a reliable completeness flag for mentions."""
    inline = service["values"]["workout_log"]["session_name"]
    first = property_items("title", "title", inline)
    first.update(has_more=True, next_cursor="title-next")
    extra = {"type": "mention", "mention": {"type": "page", "page": {"id": PAGE_IDS["exercise"]}}, "plain_text": "Fictional reference"}
    service["properties"][(PAGE_IDS["workout_log"], "title")] = [
        (None, first), ("title-next", property_items("title", "title", [extra]))
    ]
    result = extractor.extract_workouts(service["config"])
    assert result["sources"]["workout_log"]["records"][0]["properties"]["session_name"]["value"] == inline + [extra]


@pytest.mark.parametrize("problem", ["preflight", "identity", "schema", "relation_target"])
def test_configuration_and_schema_gate_precede_any_record_query(service, problem, capsys):
    """Real validators must pass before any source records can be requested."""
    if problem == "preflight":
        del service["config"]["sources"]["exercise"]
    elif problem == "identity":
        service["schemas"]["exercise"]["id"] = SOURCE_IDS["workout_log"]
    elif problem == "schema":
        service["schemas"]["exercise"]["properties"].clear()
    else:
        prop(service["schemas"]["exercise_entries"], "workout_log")["relation"]["data_source_id"] = SOURCE_IDS["exercise"]
    expect_failure(service, "preflight|schema verification", capsys)
    assert all(method == "GET" and "/data_sources/" in path for method, path, _, _ in service["calls"])
    if problem == "preflight":
        assert service["calls"] == []


@pytest.mark.parametrize("duplicate_id", [PAGE_IDS["exercise_entries"], PAGE_IDS["exercise_entries"].replace("-", "")])
def test_duplicate_page_ids_fail_instead_of_deduplicating(service, duplicate_id, capsys):
    """Treat repeated semantic page UUIDs as integrity failures, including alternate spellings."""
    duplicate = deepcopy(service["pages"]["exercise_entries"])
    duplicate["id"] = duplicate_id
    service["queries"]["exercise_entries"] = [(None, envelope([service["pages"]["exercise_entries"], duplicate]))]
    expect_failure(service, "Duplicate Notion page", capsys)


def test_duplicate_page_id_across_query_pages_fails(service, capsys):
    """Reject a repeated page ID on the next API page without returning or reporting partial success."""
    first = service["pages"]["exercise_entries"]
    duplicate = deepcopy(first)
    service["queries"]["exercise_entries"] = [
        (None, envelope([first], "duplicate-next", True)),
        ("duplicate-next", envelope([duplicate])),
    ]
    # The helper requires ExtractionError and empty output, so neither a partial
    # result nor a success report can satisfy this scenario.
    expect_failure(service, "Duplicate Notion page ID", capsys)
    query_calls = [call for call in service["calls"] if call[0] == "POST"]
    assert len(query_calls) == 2
    assert query_calls[1][2]["start_cursor"] == "duplicate-next"
    assert service["queries"]["exercise_entries"] == []

def test_repeated_record_cursor_fails(service, capsys):
    """Stop a pagination cycle before looping or reporting its accumulated records."""
    second = deepcopy(service["pages"]["exercise_entries"])
    second["id"] = "30000000-0000-4000-8000-000000000004"
    service["queries"]["exercise_entries"] = [
        (None, envelope([service["pages"]["exercise_entries"]], "cycle", True)),
        ("cycle", envelope([second], "cycle", True)),
    ]
    expect_failure(service, "cursor repeated", capsys)


@pytest.mark.parametrize("mutation, category", [
    ({"object": "error"}, "pagination response"),
    ({"results": None}, "pagination fields"),
    ({"has_more": 1}, "pagination fields"),
    ({"has_more": True, "next_cursor": None}, "pagination is incomplete"),
    ({"has_more": True, "next_cursor": ""}, "pagination is incomplete"),
    ({"has_more": False, "next_cursor": "unexpected"}, "termination"),
    ({"request_status": {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}}, "incomplete"),
    ({"request_status": "fictional_private_bad_status"}, "invalid query result"),
])
def test_malformed_and_capped_query_lists_cannot_succeed(service, mutation, category, capsys):
    """Check terminal integrity signals independently of the number of returned rows."""
    service["queries"]["exercise_entries"][0][1].update(mutation)
    expect_failure(service, category, capsys)


@pytest.mark.parametrize("key", ["results", "has_more", "next_cursor"])
def test_missing_pagination_fields_fail(service, key, capsys):
    """A missing pagination field must not be guessed as successful termination."""
    del service["queries"]["exercise_entries"][0][1][key]
    expect_failure(service, "pagination fields", capsys)


@pytest.mark.parametrize("key, value, category", [
    ("object", "data_source", "page object"),
    ("id", "fictional_private_bad_id", "identifier"),
    ("created_time", None, "timestamp"),
    ("last_edited_time", "2026-01-02T03:14:05", "timezone"),
    ("parent", None, "parent"),
    ("properties", [], "properties"),
    ("is_archived", "false", "archive/trash"),
])
def test_malformed_page_fields_fail(service, key, value, category, capsys):
    """Preserve source metadata only after checking its structure, without invented defaults."""
    service["pages"]["exercise_entries"][key] = value
    expect_failure(service, category, capsys)


def test_wrong_page_parent_fails(service, capsys):
    """Reject a well-formed page UUID whose owning data source disagrees with the query."""
    service["pages"]["exercise_entries"]["parent"]["data_source_id"] = SOURCE_IDS["exercise"]
    expect_failure(service, "different source", capsys)


@pytest.mark.parametrize("problem", ["missing", "type", "missing_value", "bool_number", "duplicate_id", "malformed_relation"])
def test_malformed_mapped_values_fail(service, problem, capsys):
    """Distinguish valid null numbers from absent, incompatible, or ambiguous properties."""
    page = service["pages"]["exercise_entries"]
    if problem == "missing":
        del page["properties"]["  🏋️ fictional_private_set_1_weight  "]
        category = "required page property"
    elif problem == "type":
        prop(page, "set_1_weight")["type"] = "title"
        category = "required page property"
    elif problem == "missing_value":
        del prop(page, "set_1_weight")["number"]
        category = "required page property"
    elif problem == "bool_number":
        prop(page, "set_1_weight")["number"] = True
        category = "numeric value"
    elif problem == "duplicate_id":
        prop(page, "set_1_reps")["id"] = "w1"
        category = "Duplicate page property"
    else:
        prop(page, "workout_log")["relation"] = [{"id": None}]
        category = "identifier"
    expect_failure(service, category, capsys)


@pytest.mark.parametrize("problem", ["prefix", "no_expansion", "cursor", "item_id", "item_type"])
def test_relation_expansion_integrity(service, problem, capsys):
    """Reject partial, changed, ambiguous, or malformed relation-property pagination."""
    relation = prop(service["pages"]["exercise_entries"], "workout_log")
    relation["has_more"] = True
    extra = {"id": "30000000-0000-4000-8000-000000000005"}
    response = property_items("rLog", "relation", relation["relation"] + [extra])
    queue = [(None, response)]
    if problem == "prefix":
        response["results"].reverse()
        category = "inline prefix"
    elif problem == "no_expansion":
        response["results"].pop()
        category = "retrieval is incomplete"
    elif problem == "cursor":
        response.update(has_more=True, next_cursor="same")
        following = property_items("rLog", "relation", [extra])
        following.update(has_more=True, next_cursor="same")
        queue.append(("same", following))
        category = "cursor repeated"
    elif problem == "item_id":
        response["results"][0]["id"] = "fictional_private_unexpected_property"
        category = "identity or type"
    else:
        response["results"][0]["type"] = "number"
        category = "identity or type"
    service["properties"][(PAGE_IDS["exercise_entries"], "rLog")] = queue
    expect_failure(service, category, capsys)


@pytest.mark.parametrize("failure_stage", ["later_source", "later_page", "title_expansion"])
def test_late_failures_never_return_partial_extraction(service, failure_stage, capsys):
    """Discard accumulated work after a later source, page, or required property failure."""
    error = extractor.schema.NotionRequestError("Notion retry limit reached.")
    if failure_stage == "later_source":
        service["queries"]["exercise"] = [(None, error)]
    elif failure_stage == "later_page":
        service["queries"]["exercise_entries"] = [
            (None, envelope([service["pages"]["exercise_entries"]], "later", True)), ("later", error)
        ]
    else:
        service["properties"][(PAGE_IDS["exercise"], "title")] = [(None, error)]
    expect_failure(service, "retry limit", capsys)


def test_unrelated_display_names_and_order_do_not_identify_values(service):
    """Match opaque IDs after reordering/renaming fields and adding an unrelated property."""
    for page in service["pages"].values():
        page["properties"] = {f" renamed 🧪 {index}\t": value for index, value in enumerate(reversed(list(page["properties"].values())))}
        page["properties"]["fictional_private_extra"] = {"id": "extra", "type": "number", "number": 999}
    result = extractor.extract_workouts(service["config"])
    assert result["sources"]["exercise_entries"]["records"][0]["properties"]["set_3_reps"]["value"] == 4
    assert "extra" not in result["sources"]["exercise_entries"]["records"][0]["properties"]


def test_identical_responses_produce_identical_results(service):
    """Do not add execution timestamps, random keys, or inferred measurements to output."""
    queries = deepcopy(service["queries"])
    properties = deepcopy(service["properties"])
    first = extractor.extract_workouts(service["config"])
    service["queries"] = queries
    service["properties"] = properties
    second = extractor.extract_workouts(service["config"])
    assert first == second
    first["sources"]["exercise_entries"]["records"][0]["properties"]["workout_log"]["value"][0]["id"] = "changed_copy"
    assert prop(service["pages"]["exercise_entries"], "workout_log")["relation"] == [{"id": PAGE_IDS["workout_log"]}]


def test_extraction_does_not_open_files_or_emit_values(service, monkeypatch, capsys):
    """Guard file access only around extraction so pytest can still report failures normally."""
    import builtins
    from pathlib import Path

    def blocked(*args, **kwargs):
        """Fail before an unexpected read or write reaches disk."""
        pytest.fail("Extraction attempted file I/O.")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", blocked)
        guard.setattr(Path, "open", blocked)
        guard.setattr(extractor.schema.os, "open", blocked)
        result = extractor.extract_workouts(service["config"])
    assert len(result["sources"]) == 3
    output = capsys.readouterr()
    assert output.out == output.err == ""


@pytest.fixture
def transport(monkeypatch):
    """Exercise the real shared HTTP helper with queued responses and no real sleeping/network."""
    state = {"statuses": [200], "headers": {}, "bodies": {}, "requests": [], "connections": [], "sleeps": []}
    monkeypatch.setattr(extractor.schema.os, "environ", {"NOTION_TOKEN": "secret_token"})
    monkeypatch.setattr(extractor.schema.time, "sleep", state["sleeps"].append)

    def connect(host, timeout):
        """Create one synthetic connection per attempt and enforce fixed HTTPS settings."""
        assert host == "api.notion.com" and timeout == 30
        index = len(state["connections"])
        assert index < len(state["statuses"])
        connection = Mock()
        response = Mock(status=state["statuses"][index])
        payload = state["bodies"].get(index, b'{"object":"list","results":[],"has_more":false,"next_cursor":null}')
        response.getheader.side_effect = lambda name: state["headers"].get((index, name))

        def read(amount):
            """Require the bounded read used by both verifier and extractor."""
            assert amount == 1024 * 1024 + 1
            return payload[:amount]

        def request(method, path, **kwargs):
            """Record only mocked requests; assert the expected token and API version."""
            assert kwargs["headers"]["Authorization"] == "Bearer secret_token"
            assert kwargs["headers"]["Notion-Version"] == "2026-03-11"
            state["requests"].append((method, path, kwargs))

        response.read.side_effect = read
        connection.getresponse.return_value = response
        connection.request.side_effect = request
        state["connections"].append(connection)
        return connection

    monkeypatch.setattr(extractor.schema.http.client, "HTTPSConnection", connect)
    return state


def query_transport():
    """Call only the approved read-only POST query endpoint with synthetic data-source identity."""
    return extractor.schema.request_json("POST", f"/v1/data_sources/{SOURCE_IDS['exercise_entries']}/query", {"page_size": 100}, retry=True)


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 529])
def test_recoverable_http_failures_retry_with_bound(transport, status):
    """Retry recognized transient statuses without mutating the read-only query body."""
    transport["statuses"] = [status, 200]
    assert query_transport()["results"] == []
    assert len(transport["requests"]) == 2
    assert transport["sleeps"] == [1]
    assert transport["requests"][0] == transport["requests"][1]
    for connection in transport["connections"]:
        connection.close.assert_called_once_with()


def test_retry_exhaustion_is_clear_and_bounded(transport, capsys):
    """Stop after four attempts and expose no server response, authorization, or URL."""
    transport["statuses"] = [503] * 4
    with pytest.raises(extractor.schema.NotionRequestError, match="retry limit") as caught:
        query_transport()
    assert len(transport["requests"]) == 4
    assert transport["sleeps"] == [1, 2, 4]
    assert "secret_token" not in str(caught.value)
    assert "/v1/" not in str(caught.value)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 404, 409, 501])
def test_permanent_errors_and_redirects_are_not_retried(transport, status):
    """Never retry arbitrary 4xx or redirect to a server-provided URL."""
    transport["statuses"] = [status]
    with pytest.raises(extractor.schema.NotionRequestError, match="rejected"):
        query_transport()
    assert len(transport["requests"]) == 1
    assert transport["sleeps"] == []


@pytest.mark.parametrize("header, expected", [("0", 0), ("3", 3), ("60", 60), ("nonsense", 1)])
def test_retry_after_seconds_and_invalid_fallback(transport, header, expected):
    """Respect usable Retry-After values and fall back only for unusable information."""
    transport["statuses"] = [429, 200]
    transport["headers"][(0, "Retry-After")] = header
    query_transport()
    assert transport["sleeps"] == [expected]


def test_retry_after_http_date(transport):
    """Honor an HTTP-date wait without sleeping during tests."""
    transport["statuses"] = [503, 200]
    transport["headers"][(0, "Retry-After")] = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    query_transport()
    assert 17 <= transport["sleeps"][0] <= 20


def test_retry_after_too_long_fails_instead_of_retrying_early(transport):
    """Bound a run without violating the server's requested minimum pause."""
    transport["statuses"] = [429]
    transport["headers"][(0, "Retry-After")] = "61"
    with pytest.raises(extractor.schema.NotionRequestError, match="retry wait exceeds"):
        query_transport()
    assert len(transport["requests"]) == 1
    assert transport["sleeps"] == []


def test_blocked_rate_limit_is_permanent(transport):
    """A documented access-block 429 must not consume repeated attempts."""
    transport["statuses"] = [429]
    transport["bodies"][0] = b'{"additional_data":{"rate_limit_reason":"public_api_request_blocked"},"message":"fictional_private_response"}'
    with pytest.raises(extractor.schema.NotionRequestError, match="blocked"):
        query_transport()
    assert transport["sleeps"] == []


@pytest.mark.parametrize("body", [b'{"secret_token":', b'[]', b'\xff', b'{"a":1,"a":2}', b' ' * (1024 * 1024 + 1)])
def test_malformed_or_oversized_body_does_not_retry_or_leak(transport, body):
    """Decoding and integrity failures are not transient HTTP errors."""
    transport["bodies"][0] = body
    with pytest.raises(extractor.schema.NotionRequestError) as caught:
        query_transport()
    assert len(transport["requests"]) == 1
    assert transport["sleeps"] == []
    assert "secret_token" not in str(caught.value)


@pytest.mark.parametrize("method, path", [
    ("PATCH", "/v1/pages/30000000-0000-4000-8000-000000000001"),
    ("POST", "https://fictional-private.invalid/query"),
    ("GET", "/v1/search"),
    ("DELETE", "/v1/data_sources/10000000-0000-4000-8000-000000000001"),
])
def test_request_allowlist_prevents_writes_and_arbitrary_hosts(transport, method, path):
    """Reject an unsafe method or target before opening any connection."""
    with pytest.raises(extractor.schema.NotionRequestError, match="Unsupported"):
        extractor.schema.request_json(method, path)
    assert transport["connections"] == []


def test_default_verifier_client_still_does_not_retry(transport):
    """The extractor's opt-in retry policy must not alter Issue #7's default contract."""
    transport["statuses"] = [429]
    with pytest.raises(extractor.schema.NotionRequestError, match="rejected"):
        extractor.schema.request_json("GET", f"/v1/data_sources/{SOURCE_IDS['exercise_entries']}")
    assert len(transport["requests"]) == 1
    assert transport["sleeps"] == []


@pytest.mark.parametrize("failures", [1, 4])
def test_transport_failure_retries_are_bounded_and_sanitized(transport, monkeypatch, failures):
    """Retry transient socket failures but never expose their potentially sensitive text."""
    original_connect = extractor.schema.http.client.HTTPSConnection
    attempts = []

    def connect(host, timeout):
        """Fail only synthetic attempts; use the existing fake connection for recovery."""
        attempts.append(None)
        if len(attempts) <= failures:
            raise OSError("fictional_private_connection secret_token /v1/private")
        return original_connect(host, timeout)

    monkeypatch.setattr(extractor.schema.http.client, "HTTPSConnection", connect)
    if failures == 1:
        assert query_transport()["results"] == []
        assert len(attempts) == 2
        assert transport["sleeps"] == [1]
    else:
        with pytest.raises(extractor.schema.NotionRequestError, match="transport retry limit") as caught:
            query_transport()
        assert len(attempts) == 4
        assert transport["sleeps"] == [1, 2, 4]
        assert "secret_token" not in str(caught.value)
        assert "fictional_private" not in str(caught.value)


def test_missing_credentials_fail_before_any_connection(transport):
    """Only the required environment variable may authorize a request, not an alternate token key."""
    extractor.schema.os.environ.clear()
    extractor.schema.os.environ["NOTION_API_KEY"] = "secret_token"
    with pytest.raises(extractor.schema.NotionRequestError, match="token environment"):
        query_transport()
    assert transport["connections"] == []
    assert transport["sleeps"] == []


def test_new_cursor_stream_hits_safety_limit(service, monkeypatch, capsys):
    """A stream of novel cursors must still terminate at the independent pagination bound."""
    monkeypatch.setattr(extractor, "MAX_PAGINATION_PAGES", 2)
    second = deepcopy(service["pages"]["exercise_entries"])
    second["id"] = "30000000-0000-4000-8000-000000000004"
    service["queries"]["exercise_entries"] = [
        (None, envelope([service["pages"]["exercise_entries"]], "first", True)),
        ("first", envelope([second], "second", True)),
    ]
    expect_failure(service, "safety limit", capsys)


def test_untrusted_exception_text_does_not_escape_extraction(service, capsys):
    """Do not assume external adapters provide already-sanitized failures."""
    service["queries"]["exercise"] = [
        (None, RuntimeError("fictional_private_record secret_token /v1/private"))
    ]
    expect_failure(service, "failed before completion", capsys)
