"""Owner-opted Silver checks using synthetic data and a dedicated clean campaign.

The campaign retains committed rows for owner-only scoped cleanup. Set
GYM_V2_RUN_POSTGRES_TESTS=1, GYM_V2_RUN_SILVER_TESTS=1 and GYM_V2_SILVER_TEST_INVENTORY to an absolute,
new file under Python's system temporary directory before invoking this module.
Run this module separately, without parallel pytest workers or other writers.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import itertools
import json
import os
import tempfile
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from scripts import transform_silver as silver
from scripts.database import connect_database
from test_ingest_bronze import fictional_data


pytestmark = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_POSTGRES_TESTS") != "1" or os.environ.get("GYM_V2_RUN_SILVER_TESTS") != "1",
    reason="Owner opt-in requires both PostgreSQL and Silver test flags.",
)

# These identities are fictional, stable across the whole campaign, and not
# derived from implementation constants. Page and run IDs are newly generated.
DATABASES = {
    "exercise_entries": "11000000-0000-4000-8000-000000000001",
    "workout_log": "11000000-0000-4000-8000-000000000002",
    "exercise": "11000000-0000-4000-8000-000000000003",
}
SOURCES = {
    "exercise_entries": "22000000-0000-4000-8000-000000000001",
    "workout_log": "22000000-0000-4000-8000-000000000002",
    "exercise": "22000000-0000-4000-8000-000000000003",
}
CLOCK = itertools.count()
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def verified_connection():
    """Fail closed unless the connection is the isolated test runtime."""
    connection = connect_database("test")
    try:
        identity = connection.execute(
            "SELECT pg_catalog.current_database(), session_user, current_user"
        ).fetchone()
        if identity != ("gym_v2_test", "gym_v2_test_runtime", "gym_v2_test_runtime") or connection.autocommit:
            raise AssertionError("Silver integration requires the isolated test runtime.")
        connection.rollback()
        return connection
    except Exception:
        connection.close()
        raise


@pytest.fixture(scope="session")
def clean_campaign():
    """Require an empty initial history and an exclusive fresh inventory file."""
    raw = os.environ.get("GYM_V2_SILVER_TEST_INVENTORY", "")
    path = Path(raw)
    if not path.is_absolute() or not path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        pytest.fail("A new Silver inventory path in the system temporary directory is required.")
    # Exclusive creation prevents accidentally mixing campaigns or losing IDs.
    try:
        with path.open("x", encoding="ascii") as inventory:
            inventory.flush()
            os.fsync(inventory.fileno())
    except OSError:
        pytest.fail("The Silver campaign inventory must be a new writable file.")
    connection = verified_connection()
    try:
        counts = connection.execute("""
            SELECT (SELECT count(*) FROM bronze.ingestion_runs),
                   (SELECT count(*) FROM bronze.source_records),
                   (SELECT count(*) FROM silver.exercises),
                   (SELECT count(*) FROM silver.workout_sessions),
                   (SELECT count(*) FROM silver.exercise_entries),
                   (SELECT count(*) FROM silver.measurement_versions),
                   (SELECT count(*) FROM silver.relationship_history),
                   (SELECT count(*) FROM silver.validation_issues),
                   (SELECT count(*) FROM silver.processed_runs)
        """).fetchone()
        if counts != (0,) * 9:
            pytest.fail("Silver verification requires a clean synthetic test database.")
    finally:
        connection.rollback()
        connection.close()
    return path


class Campaign:
    """Make an independently specified sequence of synthetic Bronze observations."""

    def __init__(self, inventory, extraction):
        """Copy the extraction and create new page IDs for this test case."""
        self.inventory = inventory
        self.extraction = deepcopy(extraction)
        self.ids = {name: uuid4() for name in DATABASES}
        for name, source in self.extraction["sources"].items():
            record = source["records"][0]
            source["database_id"] = DATABASES[name]
            source["data_source_id"] = SOURCES[name]
            record["page_id"] = str(self.ids[name])
            record["parent"]["data_source_id"] = SOURCES[name]
        self.entry = self.extraction["sources"]["exercise_entries"]["records"][0]
        self.entry["properties"]["exercise"]["value"] = [{"id": str(self.ids["exercise"])}]
        self.entry["properties"]["workout_log"]["value"] = [{"id": str(self.ids["workout_log"])}]

    def insert(self, connection=None, *, null_manifest=False, started_override=None,
               completed_override=None, run_override=None, manifest_mutation=None,
               source_overrides=None, payload_mutation=None):
        """Inventory the run and all pages durably before the first database write."""
        run_id = run_override or uuid4()
        with self.inventory.open("a", encoding="ascii") as inventory:
            pages = {
                name: sorted({str(self.ids[name])} | {
                    record["page_id"] for record in source["records"]
                }) for name, source in self.extraction["sources"].items()
            }
            targets = sorted({
                target["id"]
                for record in self.extraction["sources"]["exercise_entries"]["records"]
                for field in ("exercise", "workout_log")
                for target in record["properties"][field]["value"]
            })
            inventory.write(json.dumps({"run_id": str(run_id), "pages": pages, "targets": targets},
                                       sort_keys=True) + "\n")
            inventory.flush()
            os.fsync(inventory.fileno())
        started = started_override or BASE + timedelta(seconds=next(CLOCK) * 10)
        completed = completed_override or started + timedelta(seconds=1)
        source_ids = {name: source["data_source_id"]
                      for name, source in self.extraction["sources"].items()}
        source_ids.update(source_overrides or {})
        manifest = {name: {"database_id": source["database_id"], "data_source_id": source_ids[name],
                           "record_count": len(source["records"])}
                    for name, source in self.extraction["sources"].items()}
        if manifest_mutation is not None:
            manifest_mutation(manifest)
        own_connection = connection is None
        connection = connection or verified_connection()
        try:
            connection.execute("INSERT INTO bronze.ingestion_runs "
                "(run_id, started_at, extraction_completed_at, source_manifest) VALUES (%s, %s, %s, %s)",
                (run_id, started, completed, None if null_manifest else Jsonb(manifest)))
            for name, source in self.extraction["sources"].items():
                for record in source["records"]:
                    payload = deepcopy(record)
                    if payload_mutation is not None:
                        payload_mutation(name, payload)
                    connection.execute("INSERT INTO bronze.source_records "
                        "(run_id, page_id, source_name, database_id, data_source_id, source_created_at, "
                        "source_last_edited_at, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (run_id, record["page_id"], name, source["database_id"], source_ids[name],
                         record["created_time"], record["last_edited_time"], Jsonb(payload)))
            if own_connection:
                connection.commit()
            return run_id
        finally:
            if own_connection:
                connection.close()

    def process(self):
        """Persist one full extraction and process pending history with the real CLI API."""
        run = self.insert()
        assert silver.transform("test") >= 1
        return run

    def read(self, sql, parameters=()):
        """Inspect committed state using an independent verified runtime connection."""
        connection = verified_connection()
        try:
            return connection.execute(sql, parameters).fetchall()
        finally:
            connection.rollback()
            connection.close()

    def versions(self):
        """Read accepted versions in their chronological sequence."""
        return self.read("SELECT version_number, set_1_weight, set_1_reps, set_3_weight, "
                         "treadmill_km FROM silver.measurement_versions WHERE entry_id = %s "
                         "ORDER BY version_number", (self.ids["exercise_entries"],))

    def eligible(self):
        """Read this fixture's latest reporting state."""
        return self.read("SELECT reporting_eligible FROM silver.exercise_entries WHERE page_id = %s",
                         (self.ids["exercise_entries"],))[0][0]


@pytest.fixture
def campaign(clean_campaign, fictional_data):
    """Isolate each test's synthetic pages while retaining a single ordered campaign."""
    _, extraction = fictional_data
    return Campaign(clean_campaign, extraction)


def test_measurement_chronology_and_non_measurement_changes(campaign):
    """S01-S04, S16, S17, S21, S24-S26: preserve only meaningful versions."""
    properties = campaign.entry["properties"]
    campaign.process()
    assert len(campaign.versions()) == 1
    campaign.process()
    properties["completed"]["value"] = True
    campaign.process()
    assert len(campaign.versions()) == 1
    properties["set_1_weight"]["value"] = 0
    campaign.process()
    properties["set_3_weight"]["value"] = 12.5
    campaign.process()
    properties["treadmill_km"]["value"] = None
    campaign.process()
    properties["treadmill_km"]["value"] = 1.25
    properties["set_3_weight"]["value"] = 72.5
    properties["set_1_weight"]["value"] = 60.5
    campaign.process()
    versions = campaign.versions()
    assert [row[0] for row in versions] == [1, 2, 3, 4, 5]
    assert [row[1] for row in versions] == [60.5, 0, 0, 0, 60.5]
    assert [row[3] for row in versions] == [72.5, 72.5, 12.5, 12.5, 72.5]
    assert [row[4] for row in versions] == [1.25, 1.25, 1.25, None, 1.25]


@pytest.mark.parametrize("field,value", [
    ("set_1_weight", -1), ("set_1_reps", 0), ("set_1_reps", -1),
    ("set_1_reps", 2.5), ("treadmill_km", -0.1),
])
def test_invalid_correction_keeps_whole_accepted_version(campaign, field, value):
    """S05, S22, S23, S38: reject the whole correction, never round reps."""
    campaign.process()
    original = campaign.versions()
    campaign.entry["properties"][field]["value"] = value
    run = campaign.process()
    assert campaign.versions() == original
    assert campaign.eligible() is True
    issues = campaign.read("SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
                           (run, campaign.ids["exercise_entries"]))
    assert ("invalid_measurement",) in issues


def test_invalid_new_entry_has_no_accepted_measurement(campaign):
    """S06: an invalid first observation cannot enter reporting."""
    campaign.entry["properties"]["set_1_reps"]["value"] = 0
    campaign.process()
    assert campaign.versions() == []
    assert campaign.eligible() is False


def test_empty_and_incomplete_sets_are_retained(campaign):
    """S07: incomplete or entirely empty sets are valid source observations."""
    for name in ("set_1_weight", "set_1_reps", "set_2_weight", "set_2_reps", "set_3_weight", "set_3_reps"):
        campaign.entry["properties"][name]["value"] = None
    campaign.entry["properties"]["set_1_weight"]["value"] = 0
    campaign.process()
    assert campaign.versions()[0][1:3] == (0, None)
    assert campaign.eligible() is True
    campaign.entry["properties"]["set_1_weight"]["value"] = None
    campaign.process()
    assert campaign.versions()[-1][1:4] == (None, None, None)
    assert campaign.eligible() is True


@pytest.mark.parametrize("relation,variant", [
    ("workout_log", "missing"), ("workout_log", "multiple"), ("workout_log", "unresolved"),
    ("exercise", "missing"), ("exercise", "multiple"), ("exercise", "unresolved"),
])
def test_bad_relationship_is_flagged_and_excluded(campaign, relation, variant):
    """S08-S10 and S27: no relationship is inferred from names or dates."""
    good_entry = deepcopy(campaign.entry)
    good_entry["page_id"] = str(uuid4())
    campaign.extraction["sources"]["exercise_entries"]["records"].append(good_entry)
    current = campaign.entry["properties"][relation]["value"]
    other = {"id": str(uuid4())}
    campaign.entry["properties"][relation]["value"] = (
        [] if variant == "missing" else [other] if variant == "unresolved" else current + [other]
    )
    run = campaign.process()
    assert campaign.eligible() is False
    assert campaign.read("SELECT reporting_eligible FROM silver.exercise_entries WHERE page_id = %s",
                         (good_entry["page_id"],)) == [(True,)]
    reason = ("workout_relation_" if relation == "workout_log" else "exercise_relation_") + variant
    assert (reason,) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (run, campaign.ids["exercise_entries"]),
    )


def test_missing_then_restored_dimension_reevaluates_eligibility(campaign):
    """S11, S14, S30: a new dimension is recognized, retained, and restored."""
    campaign.process()
    assert campaign.eligible() is True
    exercise = campaign.extraction["sources"]["exercise"]["records"].pop()
    campaign.process()
    assert campaign.eligible() is False
    campaign.extraction["sources"]["exercise"]["records"].append(exercise)
    campaign.process()
    assert campaign.eligible() is True
    assert len(campaign.versions()) == 1


def test_rename_and_invalid_relationship_do_not_rewrite_measurements(campaign):
    """S12, S28, S29: identity and measurement history survive association changes."""
    campaign.process()
    properties = campaign.entry["properties"]
    relationship = deepcopy(properties["exercise"]["value"])
    exercise = campaign.extraction["sources"]["exercise"]["records"][0]
    exercise["properties"]["exercise_name"]["value"][0]["plain_text"] = "Renamed fictional exercise"
    campaign.process()
    assert campaign.read("SELECT name FROM silver.exercises WHERE page_id = %s",
                         (campaign.ids["exercise"],)) == [("Renamed fictional exercise",)]
    properties["exercise"]["value"] = []
    campaign.process()
    assert campaign.eligible() is False
    properties["exercise"]["value"] = relationship
    campaign.process()
    assert campaign.eligible() is True
    assert len(campaign.versions()) == 1
    assert len(campaign.read("SELECT run_id FROM silver.relationship_history WHERE entry_id = %s",
                             (campaign.ids["exercise_entries"],))) == 4


def test_missing_mapped_timestamp_remains_null(campaign):
    """S31: downstream compatibility must not invent a duration timestamp."""
    campaign.entry["properties"]["created_time"]["value"] = None
    run = campaign.process()
    assert campaign.read("SELECT created_time FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(None,)]
    assert ("missing_reporting_timestamp",) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (run, campaign.ids["exercise_entries"]),
    )
    assert campaign.eligible() is True
    assert len(campaign.versions()) == 1


def test_repeat_processing_is_idempotent(campaign):
    """S15: a successful rerun does not create another measurement or history row."""
    campaign.process()
    before = (campaign.versions(), campaign.read(
        "SELECT run_id FROM silver.relationship_history WHERE entry_id = %s",
        (campaign.ids["exercise_entries"],)))
    assert silver.transform("test") == 0
    assert before == (campaign.versions(), campaign.read(
        "SELECT run_id FROM silver.relationship_history WHERE entry_id = %s",
        (campaign.ids["exercise_entries"],)))


def test_real_writes_rollback_with_independent_inspection(campaign):
    """S18: force failure after real SQL writes, then inspect through another connection."""
    connection = verified_connection()
    try:
        run_id = campaign.insert(connection)
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run_id),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        connection.execute(sql_path.read_text(encoding="utf-8"))
        assert connection.execute("SELECT count(*) FROM silver.processed_runs WHERE run_id = %s",
                                  (run_id,)).fetchone() == (1,)
        with pytest.raises(Exception):
            connection.execute("SELECT 1 / 0")
        connection.rollback()
        assert campaign.read("SELECT run_id FROM bronze.ingestion_runs WHERE run_id = %s", (run_id,)) == []
        assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run_id,)) == []
        assert campaign.read("SELECT page_id FROM silver.exercise_entries WHERE page_id = %s",
                             (campaign.ids["exercise_entries"],)) == []
    finally:
        connection.close()


def test_bronze_rows_are_unchanged(campaign):
    """S19: processing preserves complete committed Bronze observations."""
    run = campaign.insert()
    run_query = ("SELECT run_id, started_at, extraction_completed_at, recorded_at, "
                 "source_manifest FROM bronze.ingestion_runs WHERE run_id = %s")
    before_run = campaign.read(run_query, (run,))
    query = ("SELECT run_id, page_id, source_name, database_id, data_source_id, "
             "source_created_at, source_last_edited_at, payload FROM bronze.source_records "
             "WHERE run_id = %s ORDER BY page_id")
    before = campaign.read(query, (run,))
    assert len(before_run) == 1
    assert len(before) == 3
    silver.transform("test")
    assert campaign.read(run_query, (run,)) == before_run
    assert campaign.read(query, (run,)) == before


def test_complete_empty_extraction_marks_existing_records_missing(campaign):
    """S36: zero records is complete and does not delete historical measurements."""
    campaign.process()
    for source in campaign.extraction["sources"].values():
        source["records"] = []
    campaign.process()
    assert campaign.eligible() is False
    assert len(campaign.versions()) == 1
    assert campaign.read("SELECT is_missing FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(True,)]


def test_runtime_cannot_mutate_history_or_create_schema_objects(campaign):
    """S20/S35: prove restricted runtime operations fail inside rolled-back transactions."""
    import psycopg
    campaign.process()
    connection = verified_connection()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("UPDATE silver.measurement_versions SET version_number = version_number "
                               "WHERE entry_id = %s", (campaign.ids["exercise_entries"],))
        connection.rollback()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE TABLE silver.fictional_permission_probe (id integer)")
        connection.rollback()
    finally:
        connection.rollback()
        connection.close()


def test_null_manifest_fails_without_silver_writes(campaign):
    """S32: an incompatible run is rejected without leaving partial Silver data."""
    import psycopg
    connection = verified_connection()
    try:
        run = campaign.insert(connection, null_manifest=True)
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        with pytest.raises(psycopg.Error):
            connection.execute(sql_path.read_text(encoding="utf-8"))
        connection.rollback()
        assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == []
        assert campaign.read("SELECT page_id FROM silver.exercise_entries WHERE page_id = %s",
                             (campaign.ids["exercise_entries"],)) == []
    finally:
        connection.close()

def test_corrected_association_and_invalid_changes(campaign):
    """S13, S29, S37: only valid observations can accept a changed association."""
    campaign.process()
    original_exercise = campaign.ids["exercise"]
    other_id = uuid4()
    other = deepcopy(campaign.extraction["sources"]["exercise"]["records"][0])
    other["page_id"] = str(other_id)
    campaign.extraction["sources"]["exercise"]["records"].append(other)
    properties = campaign.entry["properties"]
    properties["exercise"]["value"] = [{"id": str(other_id)}]
    properties["set_1_weight"]["value"] = -1
    campaign.process()
    campaign.process()
    assert campaign.eligible() is False
    assert campaign.read("SELECT accepted_exercise_id FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(original_exercise,)]
    assert len(campaign.versions()) == 1
    properties["set_1_weight"]["value"] = 60.5
    campaign.process()
    assert campaign.eligible() is True
    assert campaign.read("SELECT accepted_exercise_id FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(other_id,)]
    assert len(campaign.versions()) == 1
    history = campaign.read("SELECT exercise_targets FROM silver.relationship_history WHERE entry_id = %s ORDER BY run_id",
                            (campaign.ids["exercise_entries"],))
    assert len(history) == 4
    assert {tuple(row[0]) for row in history} == {(original_exercise,), (other_id,)}


def test_late_older_run_is_rejected_without_changing_history(campaign):
    """S33: an older, newly encountered run cannot be inserted into Silver history."""
    import psycopg
    campaign.process()
    before = campaign.versions()
    connection = verified_connection()
    try:
        run = campaign.insert(connection, started_override=BASE - timedelta(days=1))
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        with pytest.raises(psycopg.Error):
            connection.execute(sql_path.read_text(encoding="utf-8"))
        connection.rollback()
    finally:
        connection.close()
    assert campaign.versions() == before
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == []


def test_processed_run_with_appended_observation_fails_audit(campaign):
    """A previously processed run whose manifest no longer matches must fail closed."""
    import psycopg
    run = campaign.process()
    before = campaign.versions()
    extra = deepcopy(campaign.extraction["sources"]["exercise"]["records"][0])
    extra["page_id"] = str(uuid4())
    campaign.extraction["sources"]["exercise"]["records"].append(extra)
    connection = verified_connection()
    try:
        next_run = campaign.insert(connection)
        connection.execute("""
            INSERT INTO bronze.source_records
                (run_id, page_id, source_name, database_id, data_source_id,
                 source_created_at, source_last_edited_at, payload)
            SELECT %s, page_id, source_name, database_id, data_source_id,
                   source_created_at, source_last_edited_at, payload
            FROM bronze.source_records WHERE run_id = %s AND page_id = %s
        """, (run, next_run, extra["page_id"]))
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(next_run),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        with pytest.raises(psycopg.Error):
            connection.execute(sql_path.read_text(encoding="utf-8"))
        connection.rollback()
    finally:
        connection.close()
    assert campaign.versions() == before


def test_concurrent_processors_never_duplicate_history(campaign, monkeypatch):
    """S34: synchronize two real transactions before they compete for the lock."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, local
    run = campaign.insert()
    barrier = Barrier(2, timeout=15)
    thread_state = local()

    class SynchronizedConnection:
        """Align the first lock attempt; all SQL still executes on PostgreSQL."""

        def __init__(self, connection):
            """Wrap one verified connection without changing its transactions."""
            self.connection = connection

        def execute(self, sql, parameters=None):
            """Synchronize the first lock attempt, then execute the supplied SQL."""
            if "pg_try_advisory_xact_lock" in sql and not getattr(thread_state, "ready", False):
                thread_state.ready = True
                barrier.wait()
            return self.connection.execute(sql, parameters)

        def __getattr__(self, name):
            """Delegate other operations, including commit and close."""
            return getattr(self.connection, name)

    monkeypatch.setattr(silver, "connect_database", lambda environment: SynchronizedConnection(
        verified_connection() if environment == "test" else pytest.fail("Unexpected environment.")
    ))

    def attempt():
        """Return the processed count, or None when a contender fails closed."""
        try:
            return silver.transform("test")
        except silver.SilverTransformError:
            return None  # A competing processor is allowed to fail closed.

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: attempt(), range(2)))
    assert any(result is not None for result in results)
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == [(run,)]
    assert len(campaign.versions()) == 1


def test_numeric_equivalence_does_not_create_a_version(campaign):
    """Equal whole and decimal representations do not change a measurement."""
    campaign.entry["properties"]["set_1_weight"]["value"] = 60
    campaign.process()
    campaign.entry["properties"]["set_1_weight"]["value"] = 60.0
    campaign.process()
    assert len(campaign.versions()) == 1


@pytest.mark.parametrize("source_name", ["exercise", "workout_log", "exercise_entries"])
def test_archived_record_is_excluded_without_losing_history(campaign, source_name):
    """S14: supplied archive flags affect availability, never historical versions."""
    campaign.process()
    source = campaign.extraction["sources"][source_name]["records"][0]
    source["archived"] = True
    campaign.process()
    assert campaign.eligible() is False
    assert len(campaign.versions()) == 1
    source["archived"] = False
    campaign.process()
    assert campaign.eligible() is True
    assert len(campaign.versions()) == 1


@pytest.mark.parametrize("variant", [
    "missing_source", "extra_source", "malformed_source", "missing_identity",
    "invalid_identity", "invalid_count", "wrong_count", "record_identity_mismatch",
    "changed_source_identity",
])
def test_manifest_incompatibilities_fail_without_persisting_silver(campaign, variant):
    """S32: each independently malformed or inconsistent manifest stops the run."""
    import psycopg
    campaign.process()
    previous_versions = campaign.versions()
    alternate = "33000000-0000-4000-8000-000000000001"

    def corrupt(manifest):
        """Introduce exactly the requested synthetic manifest defect in place."""
        if variant == "missing_source":
            del manifest["exercise"]
        elif variant == "extra_source":
            manifest["fictional_extra"] = {}
        elif variant == "malformed_source":
            manifest["exercise"] = []
        elif variant == "missing_identity":
            del manifest["exercise"]["database_id"]
        elif variant == "invalid_identity":
            manifest["exercise"]["data_source_id"] = "fictional-invalid-uuid"
        elif variant == "invalid_count":
            manifest["exercise"]["record_count"] = -1
        elif variant == "wrong_count":
            manifest["exercise"]["record_count"] += 1
        elif variant == "record_identity_mismatch":
            manifest["exercise"]["data_source_id"] = alternate

    overrides = {"exercise": alternate} if variant == "changed_source_identity" else None
    if overrides:
        campaign.extraction["sources"]["exercise"]["records"][0]["parent"]["data_source_id"] = alternate
    connection = verified_connection()
    try:
        run = campaign.insert(connection, manifest_mutation=corrupt, source_overrides=overrides)
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        with pytest.raises(psycopg.Error):
            connection.execute(sql_path.read_text(encoding="utf-8"))
        connection.rollback()
    finally:
        connection.close()
    assert campaign.versions() == previous_versions
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == []


def test_tied_run_timestamps_are_ordered_by_run_uuid(campaign):
    """Equal timestamps use run UUID as the final chronological tie breaker."""
    connection = verified_connection()
    try:
        same_start = BASE + timedelta(days=1)
        first = campaign.insert(connection, started_override=same_start)
        campaign.entry["properties"]["set_1_weight"]["value"] = 61
        second = campaign.insert(connection, started_override=same_start)
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        for run in sorted((first, second)):
            connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run),))
            connection.execute(sql_path.read_text(encoding="utf-8"))
        rows = connection.execute(
            "SELECT run_id, set_1_weight FROM silver.measurement_versions "
            "WHERE entry_id = %s ORDER BY version_number", (campaign.ids["exercise_entries"],),
        ).fetchall()
        expected = {first: 60.5, second: 61}
        assert rows == [(run, expected[run]) for run in sorted((first, second))]
        connection.rollback()
    finally:
        connection.close()
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id IN (%s, %s)",
                         (first, second)) == []


@pytest.mark.parametrize("relation", ["exercise", "workout_log"])
def test_invalid_relation_then_invalid_measurement_restores_only_accepted_values(campaign, relation):
    """A rejected association cannot smuggle its measurements into reporting."""
    properties = campaign.entry["properties"]
    properties["set_1_weight"]["value"] = 60
    properties["set_1_reps"]["value"] = 8
    original_relation = deepcopy(properties[relation]["value"])
    first = campaign.process()
    unresolved_id = uuid4()
    properties[relation]["value"] = [{"id": str(unresolved_id)}]
    properties["set_1_weight"]["value"] = 70
    second = campaign.process()
    assert campaign.eligible() is False
    assert [row[1:3] for row in campaign.versions()] == [(60, 8)]
    properties[relation]["value"] = original_relation
    properties["set_1_weight"]["value"] = -10
    third = campaign.process()
    assert campaign.eligible() is True
    assert [row[1:3] for row in campaign.versions()] == [(60, 8)]
    target_column = "exercise_targets" if relation == "exercise" else "workout_targets"
    status_column = "exercise_status" if relation == "exercise" else "workout_status"
    history = campaign.read(f"SELECT run_id, {target_column}, {status_column} "
                            "FROM silver.relationship_history WHERE entry_id = %s "
                            "AND run_id IN (%s, %s, %s)",
                            (campaign.ids["exercise_entries"], first, second, third))
    assert {row[0]: (row[1], row[2]) for row in history} == {
        first: ([campaign.ids[relation]], "valid"),
        second: ([unresolved_id], "unresolved"),
        third: ([campaign.ids[relation]], "valid"),
    }
    assert campaign.read("SELECT accepted_exercise_id, accepted_workout_session_id "
                         "FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [
                             (campaign.ids["exercise"], campaign.ids["workout_log"])]
    assert ("invalid_measurement",) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (third, campaign.ids["exercise_entries"]))


@pytest.mark.parametrize("relation", ["exercise", "workout_log"])
def test_first_measurement_waits_for_resolved_relation(campaign, relation):
    """A new entry obtains its first version only after both relations resolve."""
    properties = campaign.entry["properties"]
    original = deepcopy(properties[relation]["value"])
    properties[relation]["value"] = [{"id": str(uuid4())}]
    campaign.process()
    assert campaign.versions() == []
    assert campaign.eligible() is False
    properties[relation]["value"] = original
    run = campaign.process()
    assert campaign.eligible() is True
    assert len(campaign.versions()) == 1
    assert campaign.read("SELECT run_id FROM silver.measurement_versions WHERE entry_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(run,)]


@pytest.mark.parametrize("relation,column", [
    ("exercise", "accepted_exercise_id"), ("workout_log", "accepted_workout_session_id"),
])
def test_valid_association_change_does_not_add_measurement_version(campaign, relation, column):
    """A valid association correction preserves the original measurement version."""
    first = campaign.process()
    alternate = deepcopy(campaign.extraction["sources"][relation]["records"][0])
    alternate["page_id"] = str(uuid4())
    campaign.extraction["sources"][relation]["records"].append(alternate)
    campaign.entry["properties"][relation]["value"] = [{"id": alternate["page_id"]}]
    corrected = campaign.process()
    assert campaign.eligible() is True
    assert str(campaign.read(f"SELECT {column} FROM silver.exercise_entries WHERE page_id = %s",
                             (campaign.ids["exercise_entries"],))[0][0]) == alternate["page_id"]
    assert campaign.read("SELECT run_id FROM silver.measurement_versions WHERE entry_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(first,)]
    target_column = "exercise_targets" if relation == "exercise" else "workout_targets"
    history = campaign.read(f"SELECT run_id, {target_column} FROM silver.relationship_history "
                            "WHERE entry_id = %s", (campaign.ids["exercise_entries"],))
    assert {run: [str(target) for target in targets] for run, targets in history} == {
        first: [str(campaign.ids[relation])], corrected: [alternate["page_id"]],
    }


@pytest.mark.parametrize("relation,column", [
    ("exercise", "accepted_exercise_id"), ("workout_log", "accepted_workout_session_id"),
])
def test_changed_association_requires_valid_measurements(campaign, relation, column):
    """Repeated invalid corrections cannot replace either accepted association."""
    first = campaign.process()
    source = campaign.extraction["sources"][relation]["records"]
    alternative = deepcopy(source[0])
    alternative["page_id"] = str(uuid4())
    source.append(alternative)
    properties = campaign.entry["properties"]
    properties[relation]["value"] = [{"id": alternative["page_id"]}]
    properties["set_1_weight"]["value"] = -10
    rejected = []
    for _ in range(2):
        rejected.append(campaign.process())
        assert campaign.eligible() is False
        assert campaign.read(f"SELECT {column} FROM silver.exercise_entries WHERE page_id = %s",
                             (campaign.ids["exercise_entries"],)) == [(campaign.ids[relation],)]
        assert len(campaign.versions()) == 1
    properties["set_1_weight"]["value"] = 60.5
    corrected = campaign.process()
    assert campaign.eligible() is True
    assert str(campaign.read(f"SELECT {column} FROM silver.exercise_entries WHERE page_id = %s",
                             (campaign.ids["exercise_entries"],))[0][0]) == alternative["page_id"]
    assert len(campaign.versions()) == 1
    target_column = "exercise_targets" if relation == "exercise" else "workout_targets"
    history = campaign.read(f"SELECT run_id, {target_column} FROM silver.relationship_history "
                            "WHERE entry_id = %s", (campaign.ids["exercise_entries"],))
    assert {run: [str(target) for target in targets] for run, targets in history} == {
        first: [str(campaign.ids[relation])], rejected[0]: [alternative["page_id"]],
        rejected[1]: [alternative["page_id"]], corrected: [alternative["page_id"]],
    }


def silver_snapshot(campaign):
    """Read every committed Silver row through separate verified connections."""
    tables = {
        "exercises": "page_id", "workout_sessions": "page_id", "exercise_entries": "page_id",
        "measurement_versions": "entry_id, version_number", "relationship_history": "entry_id, run_id",
        "validation_issues": "run_id, source_name, page_id, reason", "processed_runs": "run_id",
    }
    return {name: campaign.read(f"SELECT * FROM silver.{name} ORDER BY {order}")
            for name, order in tables.items()}


def test_controller_rolls_back_writes_and_stops_before_later_run(campaign, monkeypatch):
    """A real transaction failure cannot change baseline or process a later run."""
    campaign.entry["properties"]["set_1_weight"]["value"] = 60
    campaign.entry["properties"]["set_1_reps"]["value"] = 8
    baseline = campaign.process()
    before = silver_snapshot(campaign)
    campaign.entry["properties"]["set_1_weight"]["value"] = 65
    campaign.entry["properties"]["completed"]["value"] = True
    original_timestamp = campaign.entry["properties"]["created_time"]["value"]
    campaign.entry["properties"]["created_time"]["value"] = None
    campaign.extraction["sources"]["exercise"]["records"][0]["properties"]["exercise_name"]["value"][0]["plain_text"] = "Changed fictional exercise"
    failed = campaign.insert()
    campaign.entry["properties"]["set_1_weight"]["value"] = 70
    campaign.entry["properties"]["created_time"]["value"] = original_timestamp
    later = campaign.insert()
    runs = (baseline, failed, later)
    run_query = "SELECT * FROM bronze.ingestion_runs WHERE run_id IN (%s, %s, %s) ORDER BY run_id"
    records_query = ("SELECT * FROM bronze.source_records WHERE run_id IN (%s, %s, %s) "
                     "ORDER BY run_id, page_id")
    bronze_before = (campaign.read(run_query, runs), campaign.read(records_query, runs))
    assert len(bronze_before[0]) == 3
    assert len(bronze_before[1]) == 9
    transform_sql = silver._load_transform()
    reached_writes = []

    class FailAfterWrites:
        """Delegate real SQL and raise only after the failed run's writes exist."""

        def __init__(self, connection):
            """Wrap a verified connection without replacing its database operations."""
            self.connection = connection

        def execute(self, statement, parameters=None):
            """Fail only after the selected transformation has written real rows."""
            result = self.connection.execute(statement, parameters)
            if statement == transform_sql:
                assert self.connection.execute(
                    "SELECT count(*) FROM silver.processed_runs WHERE run_id = %s", (failed,)
                ).fetchone() == (1,)
                assert self.connection.execute(
                    "SELECT set_1_weight FROM silver.measurement_versions WHERE entry_id = %s AND run_id = %s",
                    (campaign.ids["exercise_entries"], failed),
                ).fetchone() == (65,)
                assert self.connection.execute(
                    "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
                    (failed, campaign.ids["exercise_entries"]),
                ).fetchall() == [("missing_reporting_timestamp",)]
                assert self.connection.execute(
                    "SELECT run_id FROM silver.relationship_history WHERE run_id = %s AND entry_id = %s",
                    (failed, campaign.ids["exercise_entries"]),
                ).fetchone() == (failed,)
                assert self.connection.execute("SELECT name FROM silver.exercises WHERE page_id = %s",
                                               (campaign.ids["exercise"],)).fetchone() == (
                                                   "Changed fictional exercise",)
                reached_writes.append(True)
                raise RuntimeError("Synthetic post-write failure")
            return result

        def __getattr__(self, name):
            """Delegate rollback, commit, and close to the real connection."""
            return getattr(self.connection, name)

    monkeypatch.setattr(silver, "connect_database", lambda environment: FailAfterWrites(verified_connection()))
    with pytest.raises(silver.SilverTransformError, match="no later runs were processed"):
        silver.transform("test")
    assert reached_writes == [True]
    assert silver_snapshot(campaign) == before
    assert (campaign.read(run_query, runs), campaign.read(records_query, runs)) == bronze_before
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id IN (%s, %s)",
                         (failed, later)) == []
    monkeypatch.setattr(silver, "connect_database", lambda environment: verified_connection())
    assert silver.transform("test") == 2
    assert campaign.read("SELECT run_id, version_number, set_1_weight FROM silver.measurement_versions "
                         "WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],)) == [
                             (baseline, 1, 60), (failed, 2, 65), (later, 3, 70)]
    assert silver.transform("test") == 0


def test_controller_processes_pending_runs_in_extraction_order(campaign):
    """Committed out-of-order observations produce chronological versions once."""
    base = BASE + timedelta(seconds=next(CLOCK) * 10)
    campaign.entry["properties"]["set_1_reps"]["value"] = 8
    runs = {}
    for offset, weight in [(3, 60), (1, 60), (2, 65)]:
        campaign.entry["properties"]["set_1_weight"]["value"] = weight
        runs[offset] = campaign.insert(started_override=base + timedelta(seconds=offset))
    assert silver.transform("test") == 3
    versions = campaign.read("SELECT run_id, version_number, set_1_weight, set_1_reps "
                             "FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                             (campaign.ids["exercise_entries"],))
    assert versions == [(runs[1], 1, 60, 8), (runs[2], 2, 65, 8), (runs[3], 3, 60, 8)]
    assert {row[0] for row in campaign.read(
        "SELECT run_id FROM silver.processed_runs WHERE run_id IN (%s, %s, %s)",
        (runs[1], runs[2], runs[3]))} == set(runs.values())
    assert silver.transform("test") == 0
    assert campaign.read("SELECT run_id, version_number, set_1_weight, set_1_reps "
                         "FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],)) == versions


def test_controller_uses_all_chronological_tie_breakers(campaign):
    """Completion time, start time, then UUID independently determine history."""
    base = BASE + timedelta(seconds=next(CLOCK) * 10)
    ids = sorted(uuid4() for _ in range(4))
    # The lowest UUID finishes last; the remaining two tie on both timestamps.
    ordered = [(ids[3], 3, 4, 60), (ids[2], 1, 5, 65),
               (ids[0], 2, 5, 70), (ids[1], 2, 5, 75)]
    for run, start, end, weight in reversed(ordered):
        campaign.entry["properties"]["set_1_weight"]["value"] = weight
        campaign.insert(run_override=run, started_override=base + timedelta(seconds=start),
                        completed_override=base + timedelta(seconds=end))
    assert silver.transform("test") == 4
    assert campaign.read("SELECT run_id, set_1_weight FROM silver.measurement_versions "
                         "WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],)) == [(item[0], item[3]) for item in ordered]
    assert silver.transform("test") == 0


def rejected_uncommitted_run(campaign, payload_mutation=None):
    """Exercise real SQL and roll back a bad run so it cannot poison the campaign."""
    import psycopg
    before = silver_snapshot(campaign)
    connection = verified_connection()
    try:
        run = campaign.insert(connection, payload_mutation=payload_mutation)
        connection.execute("SELECT set_config('gym_v2.silver_run_id', %s, true)", (str(run),))
        sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_silver_transform.sql"
        with pytest.raises(psycopg.Error):
            connection.execute(sql_path.read_text(encoding="utf-8"))
        connection.rollback()
    finally:
        connection.close()
    assert silver_snapshot(campaign) == before
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == []


@pytest.mark.parametrize("defect", [
    "page_mismatch", "page_invalid", "page_missing", "parent_type", "parent_missing",
    "parent_mismatch", "parent_invalid", "created_mismatch", "created_invalid", "created_missing",
    "edited_mismatch", "edited_invalid", "edited_missing",
])
def test_payload_lineage_defects_fail_closed(campaign, defect):
    """Each inconsistency is rejected without affecting committed Silver history."""
    campaign.process()

    def mutate(name, payload):
        """Introduce one top-level lineage defect in the entry payload only."""
        if name != "exercise_entries":
            return
        if defect == "page_mismatch":
            payload["page_id"] = str(uuid4())
        elif defect == "page_invalid":
            payload["page_id"] = "invalid-fictional-id"
        elif defect == "page_missing":
            del payload["page_id"]
        elif defect == "parent_type":
            payload["parent"]["type"] = "database_id"
        elif defect == "parent_missing":
            del payload["parent"]
        elif defect == "parent_mismatch":
            payload["parent"]["data_source_id"] = str(uuid4())
        elif defect == "parent_invalid":
            payload["parent"]["data_source_id"] = "invalid-fictional-id"
        else:
            field = "created_time" if defect.startswith("created_") else "last_edited_time"
            if defect.endswith("missing"):
                del payload[field]
            elif defect.endswith("invalid"):
                payload[field] = "fictional-invalid-timestamp"
            else:
                payload[field] = "2025-12-01T00:00:00Z"

    rejected_uncommitted_run(campaign, mutate)


def test_equivalent_payload_identity_and_timestamp_representations(campaign):
    """Lineage compares UUIDs and time instants, not their original formatting."""
    def mutate(name, payload):
        """Represent the same fictional UUIDs and instants with different text."""
        payload["page_id"] = "{" + payload["page_id"].upper() + "}"
        payload["parent"]["data_source_id"] = "{" + payload["parent"]["data_source_id"].upper() + "}"
        payload["created_time"] = "2026-01-02T05:04:05+02:00"
        payload["last_edited_time"] = "2026-01-01T22:14:05-05:00"

    run = campaign.insert(payload_mutation=mutate)
    assert silver.transform("test") == 1
    assert campaign.read("SELECT run_id FROM silver.processed_runs WHERE run_id = %s", (run,)) == [(run,)]


@pytest.mark.parametrize("value", [
    "2026-01-02T03:04:05Z", "2026-01-02T05:04:05+02:00",
    "2026-01-02T03:04:05.000000Z", "2026-01-01T22:04:05-05:00",
])
def test_reporting_timestamp_accepts_complete_equivalent_instants(campaign, value):
    """Offsets and fractional precision preserve the same absolute instant."""
    campaign.entry["properties"]["created_time"]["value"] = value
    campaign.extraction["sources"]["workout_log"]["records"][0]["properties"]["created_time"]["value"] = value
    campaign.process()
    assert campaign.read("SELECT created_time FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [
                             (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),)]
    assert campaign.read("SELECT created_time FROM silver.workout_sessions WHERE page_id = %s",
                         (campaign.ids["workout_log"],)) == [
                             (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),)]
    assert campaign.eligible() is True


def test_reporting_timestamp_accepts_minute_precision_with_utc(campaign):
    """An ISO date and hour-minute clock remain valid when seconds are omitted."""
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-02T03:04Z"
    campaign.extraction["sources"]["workout_log"]["records"][0]["properties"]["created_time"]["value"] = "2026-01-02T03:04Z"
    campaign.process()
    assert campaign.read("SELECT created_time FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [
        (datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),)
    ]
    assert campaign.read("SELECT created_time FROM silver.workout_sessions WHERE page_id = %s",
                         (campaign.ids["workout_log"],)) == [
        (datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc),)
    ]
    assert campaign.eligible() is True


@pytest.mark.parametrize("value", [
    "2026-01-02", "2026-01-02T03:04:05", "2026-01-02T03Z",
    "2026-02-30T03:04:05Z", "fictional-invalid", "infinity", "2026-01-02Z",
])
@pytest.mark.parametrize("source", ["exercise_entries", "workout_log"])
def test_invalid_reporting_timestamp_fails_closed(campaign, source, value):
    """Incomplete, invalid, or timezone-free values cannot silently become timestamps."""
    campaign.process()
    campaign.extraction["sources"][source]["records"][0]["properties"]["created_time"]["value"] = value
    rejected_uncommitted_run(campaign)


@pytest.mark.parametrize("missing", ["mapping", "value", "null"])
def test_missing_reporting_timestamp_preserves_accepted_entry(campaign, missing):
    """Missing and explicit null duration inputs remain null without excluding reporting."""
    campaign.process()
    accepted = campaign.versions()
    properties = campaign.entry["properties"]
    if missing == "mapping":
        del properties["created_time"]
    elif missing == "value":
        del properties["created_time"]["value"]
    else:
        properties["created_time"]["value"] = None
    run = campaign.process()
    assert campaign.eligible() is True
    assert accepted[0][1:3] == (60.5, None)
    assert campaign.versions() == accepted
    assert campaign.read("SELECT created_time FROM silver.exercise_entries WHERE page_id = %s",
                         (campaign.ids["exercise_entries"],)) == [(None,)]
    assert ("missing_reporting_timestamp",) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (run, campaign.ids["exercise_entries"]))


def test_complete_runtime_privileges_and_guarded_denials(campaign):
    """Verify effective access and rollback every potentially destructive probe."""
    import psycopg
    campaign.process()
    tables = ("exercises", "workout_sessions", "exercise_entries", "measurement_versions",
              "relationship_history", "validation_issues", "processed_runs")
    current = {"exercises", "workout_sessions", "exercise_entries"}
    connection = verified_connection()
    try:
        assert connection.execute("SELECT has_schema_privilege(current_user, 'silver', 'USAGE'), "
                                  "has_schema_privilege(current_user, 'silver', 'CREATE'), "
                                  "pg_has_role(current_user, 'gym_v2_test_owner', 'MEMBER'), "
                                  "pg_has_role(current_user, 'gym_v2_dev_owner', 'MEMBER')").fetchone() == (
                                      True, False, False, False)
        for table in tables:
            name = f"silver.{table}"
            assert connection.execute(
                "SELECT has_table_privilege(current_user, %s, 'SELECT'), "
                "has_table_privilege(current_user, %s, 'INSERT'), "
                "has_table_privilege(current_user, %s, 'UPDATE'), "
                "has_table_privilege(current_user, %s, 'DELETE'), "
                "has_table_privilege(current_user, %s, 'TRUNCATE'), "
                "has_table_privilege(current_user, %s, 'REFERENCES'), "
                "has_table_privilege(current_user, %s, 'TRIGGER'), "
                "has_table_privilege(current_user, %s, 'MAINTAIN')",
                (name,) * 8,
            ).fetchone() == (True, True, table in current, False, False, False, False, False)
            # Empty-row operations exercise permissions without introducing test data.
            connection.execute(f"SELECT * FROM {name} WHERE FALSE")
            connection.execute(f"INSERT INTO {name} SELECT * FROM {name} WHERE FALSE")
            if table in current:
                connection.execute(f"UPDATE {name} SET page_id = page_id WHERE FALSE")
        for table in ("bronze.ingestion_runs", "bronze.source_records"):
            assert connection.execute(
                "SELECT has_table_privilege(current_user, %s, 'UPDATE'), "
                "has_table_privilege(current_user, %s, 'DELETE')", (table, table)
            ).fetchone() == (False, False)

        # Compare exact direct grants, including the optional complete Gold
        # installation, rather than accepting arbitrary grants to a known role.
        assert connection.execute("""
            WITH expected(object_name, grantee, grantor, privilege_type, is_grantable) AS (
                SELECT 'silver', 'gym_v2_test_owner'::regrole, 'gym_v2_test_owner'::regrole, p, false
                    FROM unnest(ARRAY['USAGE','CREATE']) p
                UNION ALL SELECT t, 'gym_v2_test_owner'::regrole, 'gym_v2_test_owner'::regrole, p, false
                    FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries','measurement_versions',
                                      'relationship_history','validation_issues','processed_runs']) t
                    CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p
                UNION ALL SELECT 'silver', 'gym_v2_test_runtime'::regrole, 'gym_v2_test_owner'::regrole, 'USAGE', false
                UNION ALL SELECT t, 'gym_v2_test_runtime'::regrole, 'gym_v2_test_owner'::regrole, p, false
                    FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries','measurement_versions',
                                      'relationship_history','validation_issues','processed_runs']) t
                    CROSS JOIN unnest(ARRAY['SELECT','INSERT']) p
                UNION ALL SELECT t, 'gym_v2_test_runtime'::regrole, 'gym_v2_test_owner'::regrole, 'UPDATE', false
                    FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries']) t
                UNION ALL SELECT 'silver', to_regrole('gym_v2_test_gold_runtime'), 'gym_v2_test_owner'::regrole, 'USAGE', false
                    WHERE to_regnamespace('gold') IS NOT NULL
                UNION ALL SELECT t, to_regrole('gym_v2_test_gold_runtime'), 'gym_v2_test_owner'::regrole, 'SELECT', false
                    FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries','measurement_versions','processed_runs']) t
                    WHERE to_regnamespace('gold') IS NOT NULL
            ), actual AS (
                SELECT 'silver'::text AS object_name, a.grantee, a.grantor, a.privilege_type, a.is_grantable FROM pg_namespace n,
                    LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
                    WHERE n.nspname = 'silver'
                UNION ALL
                SELECT c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
                    LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
                    WHERE n.nspname = 'silver' AND c.relkind = 'r'
            )
            SELECT count(*) FROM expected e FULL JOIN actual a
                USING (object_name, grantee, grantor, privilege_type, is_grantable)
                WHERE e.object_name IS NULL OR a.object_name IS NULL
        """).fetchone() == (0,)
        assert connection.execute("""
            SELECT count(*) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'silver' AND a.attnum > 0 AND a.attacl IS NOT NULL
        """).fetchone() == (0,)

        probes = []
        for table in tables:
            probes.extend([f"DELETE FROM silver.{table} WHERE FALSE", f"TRUNCATE silver.{table}"])
            if table not in current:
                probes.append(f"UPDATE silver.{table} SET run_id = run_id WHERE FALSE")
        probes.extend([
            "CREATE TABLE silver.fictional_permission_probe (id integer)",
            "ALTER TABLE silver.exercises ADD COLUMN fictional_permission_probe integer",
            "DROP TABLE silver.exercises",
            "UPDATE bronze.ingestion_runs SET started_at = started_at WHERE FALSE",
            "UPDATE bronze.source_records SET source_name = source_name WHERE FALSE",
            "DELETE FROM bronze.ingestion_runs WHERE FALSE",
            "DELETE FROM bronze.source_records WHERE FALSE",
        ])
        for statement in probes:
            connection.execute("SAVEPOINT permission_probe")
            try:
                with pytest.raises(psycopg.Error) as error:
                    connection.execute(statement)
                assert error.value.sqlstate == "42501"
            finally:
                # Roll back even an unexpected success before the assertion escapes.
                connection.execute("ROLLBACK TO SAVEPOINT permission_probe")
                connection.execute("RELEASE SAVEPOINT permission_probe")
    finally:
        connection.rollback()
        connection.close()
