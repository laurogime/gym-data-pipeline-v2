"""Owner-opted synthetic PostgreSQL checks; generated run IDs require owner cleanup.

Set GYM_V2_RUN_POSTGRES_TESTS=1 and GYM_V2_TEST_RUN_INVENTORY to an absolute
file in the system temporary directory before running this module. Every run
ID is durably appended before database access, even if a test is interrupted.
The owner must use the documented, narrowly scoped administrative cleanup and
verify it in a separate transaction. No runtime deletion is performed here.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import tempfile
from threading import Barrier
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from scripts import ingest_bronze as loader
from scripts.database import connect_database
from test_ingest_bronze import COMPLETED, STARTED, fictional_data


pytestmark = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_POSTGRES_TESTS") != "1",
    reason="Owner opt-in required: GYM_V2_RUN_POSTGRES_TESTS=1.",
)


@pytest.fixture
def synthetic_ids():
    """Record every possible fixture ID durably before any test can connect."""
    ids = [uuid4(), uuid4(), uuid4()]
    raw_path = os.environ.get("GYM_V2_TEST_RUN_INVENTORY", "")
    try:
        path = Path(raw_path)
        if not path.is_absolute() or not path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
            raise ValueError
        # Only generated UUIDs enter this file; do not read or record credentials.
        with path.open("a", encoding="ascii") as inventory:
            for identifier in ids:
                inventory.write(str(identifier) + "\n")
            inventory.flush()
            os.fsync(inventory.fileno())
    except (OSError, ValueError):
        raise AssertionError("A writable synthetic run inventory in the system temporary directory is required.") from None
    return ids


def verified_connection():
    """Independently confirm the isolated runtime identity before any test write."""
    connection = connect_database("test")
    try:
        identity = connection.execute(
            "SELECT pg_catalog.current_database(), session_user, current_user"
        ).fetchone()
        if identity != ("gym_v2_test", "gym_v2_test_runtime", "gym_v2_test_runtime") or connection.autocommit:
            raise AssertionError("Refusing a connection outside the isolated test runtime.")
        connection.rollback()
        return connection
    except Exception:
        connection.close()
        raise


@pytest.fixture
def isolated_database(monkeypatch, synthetic_ids):
    """Route loader connections through the independent identity check."""
    monkeypatch.setattr(loader, "connect_database", lambda environment: verified_connection()
                        if environment == "test" else pytest.fail("Unexpected database environment."))
    return synthetic_ids


def snapshot(identifier):
    """Observe only this generated run from a fresh, independent connection."""
    connection = verified_connection()
    try:
        run = connection.execute(
            "SELECT run_id, started_at, extraction_completed_at, source_manifest, recorded_at "
            "FROM bronze.ingestion_runs WHERE run_id = %s",
            (identifier,),
        ).fetchone()
        rows = connection.execute(
            """SELECT page_id, source_name, database_id, data_source_id,
                      source_created_at, source_last_edited_at, payload, run_id
               FROM bronze.source_records WHERE run_id = %s ORDER BY page_id""", (identifier,),
        ).fetchall()
        return run, rows
    finally:
        connection.rollback()
        connection.close()


def assert_complete_fixture_snapshot(observed, identifier, extraction):
    """Compare every supplied column to fixture expectations, not prepared loader output."""
    identities = {
        "exercise_entries": ("10000000-0000-4000-8000-000000000001", "20000000-0000-4000-8000-000000000001", "30000000-0000-4000-8000-000000000001"),
        "workout_log": ("10000000-0000-4000-8000-000000000002", "20000000-0000-4000-8000-000000000002", "30000000-0000-4000-8000-000000000002"),
        "exercise": ("10000000-0000-4000-8000-000000000003", "20000000-0000-4000-8000-000000000003", "30000000-0000-4000-8000-000000000003"),
    }
    expected_manifest = {
        name: {"database_id": database, "data_source_id": source, "record_count": 1}
        for name, (database, source, _) in identities.items()
    }
    run, rows = observed
    assert run is not None
    assert run[:4] == (identifier, STARTED, COMPLETED, expected_manifest)
    assert run[4] is not None  # recorded_at is supplied by PostgreSQL.
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    edited = datetime(2026, 1, 2, 3, 14, 5, tzinfo=timezone.utc)
    expected_rows = {
        (UUID(page), name, UUID(database), UUID(source), created, edited, identifier):
        extraction["sources"][name]["records"][0]
        for name, (database, source, page) in identities.items()
    }
    assert len(rows) == len(expected_rows)
    for page, name, database, source, created_at, edited_at, payload, run_id in rows:
        assert payload == expected_rows[(page, name, database, source, created_at, edited_at, run_id)]


def test_committed_run_and_reordered_replay_preserve_full_rows(fictional_data, isolated_database):
    """L01/L02/L11: commit once; a reordered identical replay changes no rows."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    assert loader.persist_run("test", run) == (False, 1)
    before = snapshot(identifier)
    assert before[0] is not None and len(before[1]) == 3
    assert_complete_fixture_snapshot(before, identifier, extraction)
    assert {row[1]: row[6] for row in before[1]} == {
        name: extraction["sources"][name]["records"][0]
        for name in ("exercise_entries", "workout_log", "exercise")
    }
    reversed_run = replace(run, observations=tuple(reversed(run.observations)))
    assert loader.persist_run("test", reversed_run) == (True, 1)
    assert snapshot(identifier) == before


@pytest.mark.parametrize("fault", ["partial_insert", "commit_ack_lost", "before_commit"])
def test_transaction_recovery_with_real_postgresql(fictional_data, isolated_database, monkeypatch, fault):
    """L10/L16: inspect real rollback or commit outcomes before any guarded retry."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    events = []
    fault_snapshots = []
    attempts = 0

    class ObservedResult:
        """Record PostgreSQL's verification result without changing its cursor result."""

        def __init__(self, result):
            self.result = result

        def fetchone(self):
            """Capture the single replay classification returned by the database."""
            row = self.result.fetchone()
            events.append(("verified", row[0]))
            return row

    class FaultConnection:
        """Inject one failure around actual SQL while delegating transaction behavior."""

        def __init__(self, connection, first_attempt):
            self.connection = connection
            self.first_attempt = first_attempt
            self.inserts = 0
            self.partial_failure = False

        def execute(self, query, parameters=None):
            """Record claims and replay checks, and fail after a real partial insert."""
            if query.startswith("INSERT INTO bronze.ingestion_runs"):
                events.append(("claim",))
            if query.startswith("INSERT INTO bronze.source_records"):
                self.inserts += 1
                if self.first_attempt and fault == "partial_insert" and self.inserts == 2:
                    self.partial_failure = True
                    raise psycopg.errors.SerializationFailure("fictional transient failure")
            result = self.connection.execute(query, parameters)
            if query.startswith("WITH expected AS"):
                return ObservedResult(result)
            return result

        def rollback(self):
            """Inspect from a separate connection only after rollback really completes."""
            self.connection.rollback()
            if self.partial_failure:
                self.partial_failure = False
                fault_snapshots.append(snapshot(identifier))
                events.append(("rolled_back",))

        def commit(self):
            """Simulate a lost confirmation or a lost connection before commit."""
            if self.first_attempt and fault == "commit_ack_lost":
                self.connection.commit()
                fault_snapshots.append(snapshot(identifier))
                events.append(("committed_before_error",))
                raise psycopg.errors.ConnectionFailure("fictional lost confirmation")
            if self.first_attempt and fault == "before_commit":
                # Closing the real connection aborts its open transaction.
                self.connection.close()
                fault_snapshots.append(snapshot(identifier))
                events.append(("closed_before_commit",))
                raise psycopg.errors.ConnectionFailure("fictional lost connection")
            self.connection.commit()

        def __getattr__(self, name):
            """Delegate remaining connection behavior to Psycopg."""
            return getattr(self.connection, name)

    def connect_with_fault(environment):
        """Use verified test connections and inject the fault only once."""
        nonlocal attempts
        assert environment == "test"
        attempts += 1
        return FaultConnection(verified_connection(), attempts == 1)

    monkeypatch.setattr(loader, "connect_database", connect_with_fault)
    monkeypatch.setattr(loader.time, "sleep", lambda _: None)
    result = loader.persist_run("test", run)

    # These snapshots use fresh connections and observe committed state only.
    if fault == "commit_ack_lost":
        assert result == (True, 1)
        assert_complete_fixture_snapshot(fault_snapshots[0], identifier, extraction)
        assert events == [("claim",), ("committed_before_error",), ("verified", "identical")]
    elif fault == "before_commit":
        assert result == (False, 2)
        assert fault_snapshots == [(None, [])]
        assert events == [("claim",), ("closed_before_commit",), ("verified", "absent"), ("claim",)]
    else:
        assert result == (False, 2)
        assert fault_snapshots == [(None, [])]
        assert events == [("claim",), ("rolled_back",), ("claim",)]
    assert_complete_fixture_snapshot(snapshot(identifier), identifier, extraction)


def test_new_runs_preserve_unchanged_and_changed_observations(fictional_data, isolated_database):
    """L12/L13: later full observations do not overwrite earlier history."""
    configuration, extraction = fictional_data
    first, second, third = isolated_database
    original = loader.prepare_extraction(configuration, extraction, first, STARTED, COMPLETED)
    same = loader.prepare_extraction(configuration, extraction, second, STARTED, COMPLETED)
    changed_extraction = deepcopy(extraction)
    changed_extraction["sources"]["exercise_entries"]["records"][0]["properties"]["set_1_weight"]["value"] = 83.5
    changed = loader.prepare_extraction(configuration, changed_extraction, third, STARTED, COMPLETED)
    for run in (original, same, changed):
        assert loader.persist_run("test", run) == (False, 1)
    first_snapshot = snapshot(first)
    second_snapshot = snapshot(second)
    third_snapshot = snapshot(third)
    assert_complete_fixture_snapshot(first_snapshot, first, extraction)
    assert_complete_fixture_snapshot(second_snapshot, second, extraction)
    assert_complete_fixture_snapshot(third_snapshot, third, changed_extraction)
    first_rows = first_snapshot[1]
    second_rows = second_snapshot[1]
    third_rows = third_snapshot[1]
    assert [row[:-1] for row in first_rows] == [row[:-1] for row in second_rows]
    first_entry = next(row for row in first_rows if row[1] == "exercise_entries")
    third_entry = next(row for row in third_rows if row[1] == "exercise_entries")
    assert first_entry[0] == third_entry[0]
    assert first_entry[6]["properties"]["set_1_weight"]["value"] == 60.5
    assert third_entry[6]["properties"]["set_1_weight"]["value"] == 83.5


def test_concurrent_attempts_arbitrate_one_logical_run(fictional_data, isolated_database, monkeypatch):
    """Concurrent claims must resolve to one insertion and one verified replay."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    both_ready = Barrier(2, timeout=15)

    class SynchronizedClaim:
        """Align both verified transactions before their first unique-key claim."""

        def __init__(self, connection):
            self.connection = connection

        def execute(self, query, parameters=None):
            """Wait for the other transaction only at the run-claim statement."""
            if query.startswith("INSERT INTO bronze.ingestion_runs"):
                both_ready.wait()
            return self.connection.execute(query, parameters)

        def __getattr__(self, name):
            """Delegate connection lifecycle operations to the verified connection."""
            return getattr(self.connection, name)

    monkeypatch.setattr(loader, "connect_database", lambda environment: SynchronizedClaim(verified_connection())
                        if environment == "test" else pytest.fail("Unexpected database environment."))
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: loader.persist_run("test", run), range(2)))
    assert sorted(result[0] for result in results) == [False, True]
    assert snapshot(identifier)[0] is not None
    assert len(snapshot(identifier)[1]) == 3


@pytest.mark.parametrize("original_value, changed_value, identical", [
    (False, 0, False),
    (9007199254740993, 9007199254740992, False),
    (1, 1.0, True),
])
def test_replay_uses_postgresql_jsonb_equality(fictional_data, isolated_database,
                                              original_value, changed_value, identical):
    """Replay distinguishes JSON types and exact integers while honoring JSONB numeric equality."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    record = extraction["sources"]["exercise"]["records"][0]
    record["fictional_json_value"] = original_value
    first = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    assert loader.persist_run("test", first) == (False, 1)
    before = snapshot(identifier)
    record["fictional_json_value"] = changed_value
    second = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    if identical:
        assert loader.persist_run("test", second) == (True, 1)
    else:
        with pytest.raises(loader.PersistenceError):
            loader.persist_run("test", second)
    assert snapshot(identifier) == before


def test_failed_partial_insert_keeps_previous_run_and_rolls_back(fictional_data, isolated_database, monkeypatch):
    """L08/L15: a failed second observation leaves no new run and preserves the prior run."""
    configuration, extraction = fictional_data
    successful_id, failed_id, _ = isolated_database
    successful = loader.prepare_extraction(configuration, extraction, successful_id, STARTED, COMPLETED)
    failed = loader.prepare_extraction(configuration, extraction, failed_id, STARTED, COMPLETED)
    assert loader.persist_run("test", successful) == (False, 1)
    previous = snapshot(successful_id)

    class FailSecondInsert:
        """Inject an error only after the real first observation has been inserted."""

        def __init__(self, connection):
            self.connection = connection
            self.inserts = 0

        def execute(self, query, parameters=None):
            """Delegate SQL except for the intended partial-write failure."""
            if query.startswith("INSERT INTO bronze.source_records"):
                self.inserts += 1
                if self.inserts == 2:
                    raise RuntimeError("fictional insertion failure")
            return self.connection.execute(query, parameters)

        def __getattr__(self, name):
            """Delegate transaction and cleanup operations to the actual connection."""
            return getattr(self.connection, name)

    monkeypatch.setattr(loader, "connect_database", lambda _: FailSecondInsert(verified_connection()))
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", failed)
    assert snapshot(failed_id) == (None, [])
    assert snapshot(successful_id) == previous


@pytest.mark.parametrize("variant", ["timestamp", "payload", "typed_source"])
def test_conflicting_replay_does_not_modify_committed_run(fictional_data, isolated_database, variant):
    """A different timestamp, complete payload, or typed source metadata must conflict."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    first = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    assert loader.persist_run("test", first) == (False, 1)
    before = snapshot(identifier)
    if variant == "timestamp":
        different = replace(first, completed_at=COMPLETED + timedelta(seconds=1))
    else:
        altered_config = deepcopy(configuration)
        altered_extraction = deepcopy(extraction)
        if variant == "payload":
            altered_extraction["sources"]["exercise_entries"]["records"][0]["properties"]["set_3_reps"]["value"] = 7
        else:
            new_database = "10000000-0000-4000-8000-000000000099"
            altered_config["sources"]["exercise"]["database_id"] = new_database
            altered_extraction["sources"]["exercise"]["database_id"] = new_database
        different = loader.prepare_extraction(altered_config, altered_extraction, identifier, STARTED, COMPLETED)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", different)
    assert snapshot(identifier) == before


@pytest.mark.parametrize("empty_sources", [("exercise",), ("exercise_entries", "workout_log", "exercise")])
def test_empty_sources_persist_manifest_and_replay(fictional_data, isolated_database, empty_sources):
    """Empty sources, including a fully empty extraction, remain visible in the manifest."""
    configuration, extraction = fictional_data
    for source_name in empty_sources:
        extraction["sources"][source_name]["records"] = []
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    assert loader.persist_run("test", run) == (False, 1)
    before = snapshot(identifier)
    assert len(before[1]) == 3 - len(empty_sources)
    assert all(before[0][3][source_name]["record_count"] == 0 for source_name in empty_sources)
    assert loader.persist_run("test", run) == (True, 1)
    changed_config = deepcopy(configuration)
    changed_extraction = deepcopy(extraction)
    source_name = empty_sources[0]
    changed_id = "20000000-0000-4000-8000-000000000099"
    changed_config["sources"][source_name]["data_source_id"] = changed_id
    changed_extraction["sources"][source_name]["data_source_id"] = changed_id
    changed = loader.prepare_extraction(changed_config, changed_extraction, identifier, STARTED, COMPLETED)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", changed)
    assert snapshot(identifier) == before


def test_legacy_run_without_manifest_is_not_a_verified_replay(fictional_data, isolated_database):
    """A legacy NULL manifest remains untouched and cannot establish replay identity."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    connection = verified_connection()
    try:
        connection.execute(
            "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at) VALUES (%s, %s, %s)",
            (identifier, STARTED, COMPLETED),
        )
        connection.commit()
    finally:
        connection.close()
    before = snapshot(identifier)
    assert before[0][3] is None
    prepared = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", prepared)
    assert snapshot(identifier) == before


def test_extra_committed_observation_rejects_replay(fictional_data, isolated_database):
    """An extra page under the generated run ID prevents a false successful replay."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    assert loader.persist_run("test", run) == (False, 1)
    record = deepcopy(extraction["sources"]["exercise"]["records"][0])
    extra_id = uuid4()
    record["page_id"] = str(extra_id)
    item = next(observation for observation in run.observations if observation.source_name == "exercise")
    connection = verified_connection()
    try:
        connection.execute(
            """INSERT INTO bronze.source_records (run_id, page_id, source_name, database_id, data_source_id,
               source_created_at, source_last_edited_at, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (identifier, extra_id, item.source_name, item.database_id, item.data_source_id,
             item.source_created_at, item.source_last_edited_at, Jsonb(record)),
        )
        connection.commit()
    finally:
        connection.close()
    before = snapshot(identifier)
    assert len(before[1]) == 4
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", run)
    assert snapshot(identifier) == before


@pytest.mark.parametrize("variant", ["missing", "typed_metadata"])
def test_incomplete_or_inconsistent_stored_observation_rejects_replay(fictional_data, isolated_database, variant):
    """Create a scoped inconsistent fixture without changing its expected run or manifest."""
    configuration, extraction = fictional_data
    identifier = isolated_database[0]
    run = loader.prepare_extraction(configuration, extraction, identifier, STARTED, COMPLETED)
    connection = verified_connection()
    try:
        connection.execute(
            """INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at, source_manifest)
               VALUES (%s, %s, %s, %s::jsonb)""",
            (identifier, STARTED, COMPLETED, run.manifest_json),
        )
        for index, item in enumerate(run.observations):
            if variant == "missing" and index == 2:
                continue
            database_id = ("10000000-0000-4000-8000-000000000099"
                           if variant == "typed_metadata" and index == 0 else item.database_id)
            connection.execute(
                """INSERT INTO bronze.source_records (run_id, page_id, source_name, database_id, data_source_id,
                   source_created_at, source_last_edited_at, payload)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)""",
                (identifier, item.page_id, item.source_name, database_id, item.data_source_id,
                 item.source_created_at, item.source_last_edited_at, item.payload_json),
            )
        connection.commit()
    finally:
        connection.close()
    before = snapshot(identifier)
    with pytest.raises(loader.PersistenceError):
        loader.persist_run("test", run)
    assert snapshot(identifier) == before
