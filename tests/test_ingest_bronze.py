"""Offline Bronze-loader checks use only independently specified fictional data."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from unittest.mock import Mock
from uuid import UUID

import psycopg
import pytest

from scripts import ingest_bronze as loader


STARTED = datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc)
COMPLETED = datetime(2026, 1, 3, 0, 1, tzinfo=timezone.utc)
RUN_ID = UUID("40000000-0000-4000-8000-000000000001")
CREATED = "2026-01-02T03:04:05.000Z"
EDITED = "2026-01-02T03:14:05.000Z"

# Field names and types are specified here, independently of loader constants.
FIELDS = {
    "exercise_entries": {
        "workout_log": "relation", "exercise": "relation",
        "set_1_weight": "number", "set_1_reps": "number",
        "set_2_weight": "number", "set_2_reps": "number",
        "set_3_weight": "number", "set_3_reps": "number",
        "created_time": "created_time", "completed": "checkbox", "treadmill_km": "number",
    },
    "workout_log": {"session_name": "title", "created_time": "created_time"},
    "exercise": {"exercise_name": "title"},
}
SOURCES = {
    "exercise_entries": ("10000000-0000-4000-8000-000000000001", "20000000-0000-4000-8000-000000000001", "30000000-0000-4000-8000-000000000001"),
    "workout_log": ("10000000-0000-4000-8000-000000000002", "20000000-0000-4000-8000-000000000002", "30000000-0000-4000-8000-000000000002"),
    "exercise": ("10000000-0000-4000-8000-000000000003", "20000000-0000-4000-8000-000000000003", "30000000-0000-4000-8000-000000000003"),
}


@pytest.fixture
def fictional_data():
    """Provide isolated complete configuration and extractor-shaped source envelopes."""
    values = {
        "exercise_entries": {
            "workout_log": [{"id": SOURCES["workout_log"][2]}],
            "exercise": [{"id": SOURCES["exercise"][2]}],
            "set_1_weight": 60.5, "set_1_reps": None,
            "set_2_weight": None, "set_2_reps": 8,
            "set_3_weight": 72.5, "set_3_reps": 4,
            "created_time": CREATED, "completed": False, "treadmill_km": 1.25,
        },
        "workout_log": {"session_name": [{"type": "text", "text": {"content": "Fictional session"},
                                           "plain_text": "Fictional session", "annotations": {"bold": True}}],
                        "created_time": CREATED},
        "exercise": {"exercise_name": [{"type": "text", "text": {"content": "Fictional exercise"},
                                          "plain_text": "Fictional exercise", "href": None}]},
    }
    configuration = {"sources": {}}
    extraction = {"sources": {}}
    for source_name, expected_fields in FIELDS.items():
        database_id, data_source_id, page_id = SOURCES[source_name]
        properties = {name: {"id": "fictional_" + name, "type": kind}
                      for name, kind in expected_fields.items()}
        configuration["sources"][source_name] = {
            "database_id": database_id, "data_source_id": data_source_id, "properties": properties,
        }
        record = {
            "page_id": page_id, "created_time": CREATED, "last_edited_time": EDITED,
            "parent": {"type": "data_source_id", "data_source_id": data_source_id},
            "archived": False, "is_archived": False, "in_trash": False,
            "properties": {name: {**mapping, "value": deepcopy(values[source_name][name])}
                           for name, mapping in properties.items()},
        }
        extraction["sources"][source_name] = {
            "database_id": database_id, "data_source_id": data_source_id, "records": [record],
        }
    return configuration, extraction


@pytest.fixture
def prepared(fictional_data):
    """Prepare a run using fixed fictional identity and timestamps for reproducible assertions."""
    configuration, extraction = fictional_data
    return loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)


def test_preparation_preserves_complete_payload_and_inputs(fictional_data):
    """L02: retain each complete record, including nulls and rich-text objects."""
    configuration, extraction = fictional_data
    original = deepcopy((configuration, extraction))
    prepared = loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)
    observations = {item.source_name: item for item in prepared.observations}
    assert set(observations) == {"exercise_entries", "workout_log", "exercise"}
    for source_name in observations:
        assert json.loads(observations[source_name].payload_json) == extraction["sources"][source_name]["records"][0]
        assert observations[source_name].page_id == UUID(SOURCES[source_name][2])
        assert observations[source_name].database_id == UUID(SOURCES[source_name][0])
        assert observations[source_name].data_source_id == UUID(SOURCES[source_name][1])
        assert observations[source_name].source_created_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        assert observations[source_name].source_last_edited_at == datetime(2026, 1, 2, 3, 14, 5, tzinfo=timezone.utc)
    assert (configuration, extraction) == original


@pytest.mark.parametrize("invalid_count", [2, 1], ids=["D1-both", "D2-one"])
@pytest.mark.parametrize("timestamp_kind", ["page-metadata", "mapped-property"])
def test_required_entry_timestamps_rejected_before_persistence(
    fictional_data, monkeypatch, invalid_count, timestamp_kind
):
    """Reject D1/D2 timestamp gaps during preparation and never persist invalid input."""
    configuration, extraction = fictional_data
    entries = extraction["sources"]["exercise_entries"]["records"]
    second = deepcopy(entries[0])
    second["page_id"] = "30000000-0000-4000-8000-000000000004"
    entries.append(second)

    # Prove this same two-entry fixture is valid before introducing only the timestamp gap.
    original = deepcopy((configuration, extraction))
    prepared = loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)
    assert len(prepared.observations) == 4
    assert (configuration, extraction) == original

    extract = Mock(return_value=extraction)
    persist = Mock(return_value=(False, 1))
    connect = Mock()
    monkeypatch.setattr(loader.extractor, "extract_workouts", extract)
    monkeypatch.setattr(loader, "persist_run", persist)
    monkeypatch.setattr(loader, "connect_database", connect)
    result = loader.ingest(configuration, "dev", allow_live_extraction=True)
    assert result["status"] == "success" and result["record_count"] == 4
    persist.assert_called_once()
    persist.reset_mock()

    # For D2 the valid first record is processed before the second record fails.
    for entry in entries[-invalid_count:]:
        if timestamp_kind == "page-metadata":
            del entry["created_time"]
        else:
            entry["properties"]["created_time"]["value"] = None
    invalid_input = deepcopy((configuration, extraction))
    message = ("A source timestamp is missing or malformed" if timestamp_kind == "page-metadata"
               else "Extraction could not be prepared safely")
    with pytest.raises(loader.PreparationError, match=message) as error:
        loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)
    if timestamp_kind == "mapped-property":
        # Preparation sanitizes extractor errors, so assert the specific underlying cause too.
        assert isinstance(error.value.__context__, loader.extractor.ExtractionError)
        assert str(error.value.__context__) == "Missing or malformed source timestamp."
    with pytest.raises(loader.PreparationError, match=message) as error:
        loader.ingest(configuration, "dev", allow_live_extraction=True)
    if timestamp_kind == "mapped-property":
        assert isinstance(error.value.__context__, loader.extractor.ExtractionError)
        assert str(error.value.__context__) == "Missing or malformed source timestamp."
    assert (configuration, extraction) == invalid_input
    persist.assert_not_called()
    connect.assert_not_called()


@pytest.mark.parametrize("mutation", ["missing", "extra", "bad_database", "bad_source", "parent", "parent_type"])
def test_source_and_parent_inconsistencies_fail_before_database(fictional_data, monkeypatch, mutation):
    """L04/L05: reject mismatched source envelopes and page lineage before persistence."""
    configuration, extraction = fictional_data
    sources = extraction["sources"]
    if mutation == "missing":
        del sources["exercise"]
    elif mutation == "extra":
        sources["fictional_unexpected_source"] = {}
    elif mutation == "bad_database":
        sources["exercise"]["database_id"] = SOURCES["workout_log"][0]
    elif mutation == "bad_source":
        sources["exercise"]["data_source_id"] = SOURCES["workout_log"][1]
    elif mutation == "parent":
        sources["exercise"]["records"][0]["parent"]["data_source_id"] = SOURCES["workout_log"][1]
    else:
        sources["exercise"]["records"][0]["parent"]["type"] = "database_id"
    monkeypatch.setattr(loader, "connect_database", lambda *_: pytest.fail("Unexpected database access."))
    with pytest.raises(loader.PreparationError):
        loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)


@pytest.mark.parametrize("field", ["page_id", "source_created_at", "source_last_edited_at"])
def test_prepared_metadata_must_match_original_payload(prepared, monkeypatch, field):
    """L03/L06: valid but contradictory typed values cannot be persisted."""
    original = prepared.observations[0]
    different = (UUID("30000000-0000-4000-8000-000000000099") if field == "page_id"
                 else datetime(2025, 12, 31, tzinfo=timezone.utc))
    modified = replace(original, **{field: different})
    corrupted = replace(prepared, observations=(modified, *prepared.observations[1:]))
    monkeypatch.setattr(loader, "connect_database", lambda *_: pytest.fail("Unexpected database access."))
    with pytest.raises(loader.PreparationError):
        loader.persist_run("test", corrupted)


def test_duplicate_equivalent_page_ids_are_rejected(fictional_data):
    """L09: textual UUID variants still identify the same page across sources."""
    configuration, extraction = fictional_data
    first_page = extraction["sources"]["exercise_entries"]["records"][0]["page_id"]
    extraction["sources"]["exercise"]["records"][0]["page_id"] = "{" + first_page.upper() + "}"
    with pytest.raises(loader.PreparationError):
        loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)


@pytest.mark.parametrize("empty_sources", [("exercise",), ("exercise_entries", "workout_log", "exercise")])
def test_empty_sources_remain_in_manifest(fictional_data, empty_sources):
    """Zero observations still require each source identity and count in the manifest."""
    configuration, extraction = fictional_data
    for source_name in empty_sources:
        extraction["sources"][source_name]["records"] = []
    result = loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)
    manifest = json.loads(result.manifest_json)
    for source_name in empty_sources:
        assert manifest[source_name] == {
            "database_id": SOURCES[source_name][0], "data_source_id": SOURCES[source_name][1], "record_count": 0,
        }
    assert len(result.observations) == 3 - len(empty_sources)


def test_prepared_manifest_rejects_duplicate_source_ids_with_empty_sources(fictional_data, monkeypatch):
    """Equivalent IDs in a modified empty-source manifest must fail before a connection."""
    configuration, extraction = fictional_data
    for source in extraction["sources"].values():
        source["records"] = []
    prepared = loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)
    manifest = json.loads(prepared.manifest_json)
    source_id = manifest["workout_log"]["data_source_id"]
    manifest["exercise"]["data_source_id"] = "{" + source_id.upper() + "}"
    corrupted = replace(prepared, manifest_json=json.dumps(manifest))
    connect = Mock()
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.PreparationError):
        loader.persist_run("test", corrupted)
    connect.assert_not_called()


def test_prepared_record_rejects_missing_mapped_fields(prepared, monkeypatch):
    """A replaced payload cannot bypass the extractor's required mapped-field shape."""
    first = prepared.observations[0]
    payload = json.loads(first.payload_json)
    payload["properties"] = {}
    altered = replace(first, payload_json=json.dumps(payload))
    corrupted = replace(prepared, observations=(altered, *prepared.observations[1:]))
    connect = Mock()
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.PreparationError):
        loader.persist_run("test", corrupted)
    connect.assert_not_called()


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), {"not": {1, 2}}])
def test_non_json_payload_values_are_rejected(fictional_data, bad_value):
    """Non-finite numbers and non-JSON values cannot become valid JSONB payloads."""
    configuration, extraction = fictional_data
    extraction["sources"]["exercise"]["records"][0]["fictional_extra"] = bad_value
    with pytest.raises(loader.PreparationError):
        loader.prepare_extraction(configuration, extraction, RUN_ID, STARTED, COMPLETED)


class ScriptedConnection:
    """Model only database responses; no network or driver connection is used."""

    def __init__(self, *, claimed=True, outcome="identical", fail_insert_at=None, commit_error=None,
                 claim_error=None, broken=False):
        self.claimed = claimed
        self.outcome = outcome
        self.fail_insert_at = fail_insert_at
        self.commit_error = commit_error
        self.claim_error = claim_error
        self.broken = broken
        self.statements = []
        self.events = []
        self.insert_count = 0
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def execute(self, query, parameters=None):
        """Supply explicit canned result categories and record parameterized statements."""
        self.statements.append((query, parameters))
        self.events.append(("execute", query))
        if query.startswith("INSERT INTO bronze.ingestion_runs"):
            if self.claim_error:
                raise self.claim_error
            return Mock(fetchone=Mock(return_value=(RUN_ID,) if self.claimed else None))
        if query.startswith("INSERT INTO bronze.source_records"):
            self.insert_count += 1
            if self.insert_count == self.fail_insert_at:
                raise TransientFailure("fictional sensitive value")
        if query.startswith("WITH expected AS"):
            return Mock(fetchone=Mock(return_value=(self.outcome,)))
        return Mock()

    def commit(self):
        """Model commit success or deliberately lose confirmation."""
        self.commits += 1
        self.events.append(("commit", None))
        if self.commit_error:
            raise self.commit_error

    def rollback(self):
        """Track rollback attempts without any database activity."""
        self.rollbacks += 1

    def close(self):
        """Track discarded or released connections."""
        self.closed = True


class TransientFailure(Exception):
    """Use a fictional serialization failure for bounded retry scenarios."""

    sqlstate = "40001"


class PermissionFailure(Exception):
    """Model a permanent PostgreSQL authorization failure without private details."""

    sqlstate = "42501"


def test_one_transaction_for_complete_ingestion(prepared, monkeypatch):
    """L01: one claim and all observations precede exactly one commit."""
    connection = ScriptedConnection()
    connect = Mock(return_value=connection)
    monkeypatch.setattr(loader, "connect_database", connect)
    assert loader.persist_run("test", prepared) == (False, 1)
    assert connection.insert_count == 3 and connection.commits == 1 and connection.closed
    assert connection.rollbacks == 0
    assert connect.call_count == 1
    assert all(params is not None for sql, params in connection.statements if sql.startswith("INSERT"))
    # Record the actual call sequence so an early commit cannot pass by call counts alone.
    write_events = [(event, query) for event, query in connection.events
                    if event == "commit" or query.startswith("INSERT")]
    assert [event for event, _ in write_events] == ["execute"] * 4 + ["commit"]
    assert write_events[0][1].startswith("INSERT INTO bronze.ingestion_runs")
    assert all(query.startswith("INSERT INTO bronze.source_records") for _, query in write_events[1:-1])


@pytest.mark.parametrize("fail_insert_at", [2, 3])
def test_partial_insert_rollback_then_retry_same_prepared_run(prepared, monkeypatch, fail_insert_at):
    """L08/L10: rollback and retry retain every run and observation parameter."""
    failed = ScriptedConnection(fail_insert_at=fail_insert_at)
    succeeded = ScriptedConnection()
    connections = iter([failed, succeeded])
    monkeypatch.setattr(loader, "connect_database", lambda _: next(connections))
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    assert loader.persist_run("test", prepared) == (False, 2)
    assert failed.rollbacks == 1 and failed.commits == 0 and failed.closed
    assert succeeded.commits == 1 and succeeded.insert_count == 3 and succeeded.closed
    first_claim = next(params for query, params in failed.statements if query.startswith("INSERT INTO bronze.ingestion_runs"))
    second_claim = next(params for query, params in succeeded.statements if query.startswith("INSERT INTO bronze.ingestion_runs"))
    assert first_claim == second_claim == (
        prepared.run_id, prepared.started_at, prepared.completed_at, prepared.manifest_json,
    )
    failed_observations = [params for query, params in failed.statements
                           if query.startswith("INSERT INTO bronze.source_records")]
    retried_observations = [params for query, params in succeeded.statements
                            if query.startswith("INSERT INTO bronze.source_records")]
    expected_observations = [
        (prepared.run_id, item.page_id, item.source_name, item.database_id, item.data_source_id,
         item.source_created_at, item.source_last_edited_at, item.payload_json)
        for item in prepared.observations
    ]
    # Failure on the last insertion compares all observation parameters across attempts.
    assert len(failed_observations) == fail_insert_at
    assert failed_observations == retried_observations[:fail_insert_at]
    assert retried_observations == expected_observations


def test_retry_exhaustion_is_bounded_and_safe(prepared, monkeypatch):
    """A persistent transient failure stops after three attempts and exposes no driver detail."""
    connections = [ScriptedConnection(fail_insert_at=1) for _ in range(3)]
    connect = Mock(side_effect=connections)
    monkeypatch.setattr(loader, "connect_database", connect)
    sleep = Mock()
    monkeypatch.setattr(loader.time, "sleep", sleep)
    with pytest.raises(loader.PersistenceError) as caught:
        loader.persist_run("test", prepared)
    assert "fictional sensitive value" not in str(caught.value)
    assert connect.call_count == 3 and sleep.call_count == 2
    assert all(connection.closed and connection.rollbacks == 1 for connection in connections)


def test_existing_identical_run_is_read_only(prepared, monkeypatch):
    """L11: exact replay compares complete contents without appending or committing."""
    connection = ScriptedConnection(claimed=False)
    monkeypatch.setattr(loader, "connect_database", lambda _: connection)
    assert loader.persist_run("test", prepared) == (True, 1)
    assert connection.insert_count == 0 and connection.commits == 0 and connection.rollbacks == 1
    comparisons = [(query, params) for query, params in connection.statements if query.startswith("WITH expected AS")]
    assert len(comparisons) == 1
    query, params = comparisons[0]
    assert "count(*)" in query and "IS DISTINCT FROM" in query and "::jsonb" in query
    assert len(json.loads(params[0])) == 3


@pytest.mark.parametrize("outcome", ["conflict", "absent", "unexpected"])
def test_existing_missing_or_conflicting_run_is_rejected(prepared, monkeypatch, outcome):
    """A claimed identity with conflicting or incomplete data cannot be repaired by appending."""
    connection = ScriptedConnection(claimed=False, outcome=outcome)
    monkeypatch.setattr(loader, "connect_database", lambda _: connection)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", prepared)
    assert connection.commits == 0 and connection.insert_count == 0 and connection.closed


@pytest.mark.parametrize("outcome,expected", [("identical", (True, 1)), ("absent", (False, 2))])
def test_uncertain_commit_requires_fresh_verification(prepared, monkeypatch, outcome, expected):
    """L16: an uncertain commit is checked before either replay or a guarded retry."""
    first = ScriptedConnection(commit_error=psycopg.OperationalError("fictional_private_commit_detail"), broken=True)
    verifier = ScriptedConnection(outcome=outcome)
    retry = ScriptedConnection()
    connections = iter([first, verifier, retry])
    monkeypatch.setattr(loader, "connect_database", lambda _: next(connections))
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    assert loader.persist_run("test", prepared) == expected
    assert first.closed and verifier.closed
    assert any(query.startswith("WITH expected AS") for query, _ in verifier.statements)
    assert retry.commits == (1 if outcome == "absent" else 0)


def test_uncertain_commit_failed_verification_is_unresolved(prepared, monkeypatch):
    """Never retry blindly if the fresh verification connection itself fails."""
    first = ScriptedConnection(commit_error=RuntimeError("fictional_private_commit_detail"))
    connect = Mock(side_effect=[first, RuntimeError("fictional_private_driver_detail")])
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.UncertainCommitError) as caught:
        loader.persist_run("test", prepared)
    assert "fictional_private" not in str(caught.value)
    assert connect.call_count == 2 and first.closed


def test_extraction_failure_prevents_database_access(fictional_data, monkeypatch):
    """L07: extraction must complete before any connection or write."""
    configuration, _ = fictional_data
    monkeypatch.setattr(loader.extractor, "extract_workouts", Mock(side_effect=RuntimeError("fictional_secret")))
    connection = Mock()
    monkeypatch.setattr(loader, "connect_database", connection)
    with pytest.raises(loader.LoaderError) as caught:
        loader.ingest(configuration, "dev", allow_live_extraction=True)
    assert "fictional_secret" not in str(caught.value)
    connection.assert_not_called()


def test_connection_failure_and_cli_exceptions_are_sanitized(prepared, fictional_data, monkeypatch, capsys):
    """L14/L17: driver details and arbitrary command arguments never reach output."""
    secret = "fictional_private_token_and_measurement_987654"
    monkeypatch.setattr(loader, "connect_database", Mock(side_effect=RuntimeError(secret)))
    with pytest.raises(loader.PersistenceError) as caught:
        loader.persist_run("test", prepared)
    assert secret not in str(caught.value)
    assert loader.main(["--environment", "dev", "--config", secret]) != 0
    assert loader.main(["--environment", "test", "--config", secret, "--allow-live-extraction"]) != 0
    assert loader.main(["--unknown", secret]) != 0
    output = capsys.readouterr()
    assert secret not in output.out + output.err


def test_cli_success_reports_only_safe_summary(fictional_data, monkeypatch, capsys):
    """The authorized CLI uses synthetic extraction and emits counts, never contents."""
    configuration, extraction = fictional_data
    private_path = "fictional_sensitive_configuration_path"
    monkeypatch.setattr(loader.schema, "load_configuration", lambda _: configuration)
    extract = Mock(return_value=extraction)
    persist = Mock(return_value=(False, 1))
    monkeypatch.setattr(loader.extractor, "extract_workouts", extract)
    monkeypatch.setattr(loader, "persist_run", persist)
    assert loader.main(["--environment", "dev", "--config", private_path, "--allow-live-extraction"]) == 0
    output = capsys.readouterr()
    assert "success" in output.out.lower() and "records=3" in output.out
    assert output.err == ""
    for sensitive in (private_path, "60.5", SOURCES["exercise"][2], "Fictional session"):
        assert sensitive not in output.out
    extract.assert_called_once_with(configuration)
    persist.assert_called_once()


def test_cli_unresolved_reports_only_generated_run_reference(fictional_data, monkeypatch, capsys):
    """An unresolved outcome identifies the local run without exposing source data."""
    configuration, extraction = fictional_data
    private_path = "fictional_private_configuration_path"
    private_error = "fictional_private_driver_detail"
    monkeypatch.setattr(loader.schema, "load_configuration", lambda _: configuration)
    monkeypatch.setattr(loader.extractor, "extract_workouts", Mock(return_value=extraction))
    monkeypatch.setattr(loader, "uuid4", lambda: RUN_ID)
    persist = Mock(side_effect=loader.UncertainCommitError(private_error))
    monkeypatch.setattr(loader, "persist_run", persist)

    assert loader.main(["--environment", "dev", "--config", private_path, "--allow-live-extraction"]) != 0
    output = capsys.readouterr()
    assert "unresolved" in output.out.lower()
    assert str(RUN_ID) in output.out
    assert persist.call_args.args[1].run_id == RUN_ID
    for sensitive in (private_path, private_error, "60.5", SOURCES["exercise"][2], "Fictional session"):
        assert sensitive not in output.out + output.err


def test_cli_invalid_configuration_stops_before_api_or_database(fictional_data, monkeypatch, capsys):
    """Malformed config cannot influence an API request or a database connection."""
    configuration, _ = fictional_data
    del configuration["sources"]["exercise"]
    monkeypatch.setattr(loader.schema, "load_configuration", lambda _: configuration)
    extract = Mock()
    connect = Mock()
    monkeypatch.setattr(loader.extractor, "extract_workouts", extract)
    monkeypatch.setattr(loader, "connect_database", connect)
    assert loader.main(["--environment", "dev", "--config", "fictional_path", "--allow-live-extraction"]) != 0
    extract.assert_not_called()
    connect.assert_not_called()
    output = capsys.readouterr()
    assert "fictional_path" not in output.out + output.err


def test_programmatic_live_extraction_requires_explicit_authorization(fictional_data, monkeypatch):
    """A missing flag or synthetic-test target cannot start extraction or access PostgreSQL."""
    configuration, _ = fictional_data
    extraction = Mock()
    connection = Mock()
    monkeypatch.setattr(loader.extractor, "extract_workouts", extraction)
    monkeypatch.setattr(loader, "connect_database", connection)
    for environment, authorized in (("dev", False), ("test", True)):
        with pytest.raises(loader.PreparationError):
            loader.ingest(configuration, environment, allow_live_extraction=authorized)
    extraction.assert_not_called()
    connection.assert_not_called()


def test_unresolved_commit_stays_unresolved_after_claim_timeouts(prepared, monkeypatch):
    """An absent read does not resolve a prior commit while the unique key remains blocked."""
    first = ScriptedConnection(commit_error=psycopg.OperationalError("fictional_sensitive"), broken=True)
    verifier = ScriptedConnection(outcome="absent")
    blocked = [ScriptedConnection(claim_error=TransientFailure("fictional_sensitive")) for _ in range(2)]
    connect = Mock(side_effect=[first, verifier, *blocked])
    monkeypatch.setattr(loader, "connect_database", connect)
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    with pytest.raises(loader.UncertainCommitError):
        loader.persist_run("test", prepared)
    assert connect.call_count == 4
    assert all(item.closed for item in [first, verifier, *blocked])


def test_permanent_operational_error_is_not_retried(prepared, monkeypatch):
    """An OperationalError without a broken connection is not inherently transient."""
    connection = ScriptedConnection(claim_error=psycopg.OperationalError("fictional_private"), broken=False)
    connect = Mock(return_value=connection)
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", prepared)
    assert connect.call_count == 1 and connection.rollbacks == 1


def test_commit_serialization_failure_is_confirmed_rollback(prepared, monkeypatch):
    """A reported transaction-aborting SQLSTATE retries without uncertain-commit probing."""
    failed = ScriptedConnection(commit_error=TransientFailure("fictional_private"))
    success = ScriptedConnection()
    connect = Mock(side_effect=[failed, success])
    monkeypatch.setattr(loader, "connect_database", connect)
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    assert loader.persist_run("test", prepared) == (False, 2)
    assert connect.call_count == 2 and failed.rollbacks == 1 and success.commits == 1


def test_permanent_commit_failure_is_not_retried(prepared, monkeypatch):
    """A known authorization failure does not trigger retry or a misleading replay."""
    failed = ScriptedConnection(commit_error=PermissionFailure("fictional_private"))
    connect = Mock(return_value=failed)
    monkeypatch.setattr(loader, "connect_database", connect)
    with pytest.raises(loader.PersistenceError) as caught:
        loader.persist_run("test", prepared)
    assert "fictional_private" not in str(caught.value)
    assert connect.call_count == 1 and failed.closed
