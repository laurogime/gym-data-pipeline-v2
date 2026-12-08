"""Owner-opted Gold checks; never connect during the normal offline suite.

The campaign commits only synthetic fixtures and intentionally retains them for
owner-controlled inventory-based cleanup. Run this module alone with both Gold
and PostgreSQL opt-ins and a new inventory path under the system temp directory.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import itertools
import json
import os
import tempfile
import threading
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from scripts import ingest_bronze as bronze
from scripts import publish_gold as gold
from scripts import transform_silver as silver
from scripts.database import connect_database
from test_ingest_bronze import fictional_data


pytestmark = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_POSTGRES_TESTS") != "1"
    or os.environ.get("GYM_V2_RUN_GOLD_TESTS") != "1",
    reason="Owner opt-in requires both PostgreSQL and Gold test flags.",
)

CLOCK = itertools.count()
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def verified_connection(role="runtime"):
    """Open only the designated test identity and return an idle transaction."""
    connection = connect_database("test", role="gold") if role == "gold" else connect_database("test")
    try:
        expected = "gym_v2_test_gold_runtime" if role == "gold" else "gym_v2_test_runtime"
        actual = connection.execute("SELECT current_database(), session_user, current_user").fetchone()
        if actual != ("gym_v2_test", expected, expected) or connection.autocommit:
            raise AssertionError("A verified test runtime is required.")
        connection.rollback()
        return connection
    except Exception:
        connection.close()
        raise


@pytest.fixture(scope="session")
def clean_campaign():
    """Require a new durable inventory and no preexisting data in all 12 tables."""
    raw = os.environ.get("GYM_V2_GOLD_TEST_INVENTORY", "")
    path = Path(raw)
    if not path.is_absolute() or not path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        pytest.fail("A new Gold inventory path in the system temporary directory is required.")
    try:
        with path.open("x", encoding="ascii") as inventory:
            inventory.flush()
            os.fsync(inventory.fileno())
    except OSError:
        pytest.fail("Gold inventory must be a new writable file.")
    upstream = verified_connection()
    downstream = verified_connection("gold")
    try:
        upstream_counts = upstream.execute("""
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
        gold_counts = downstream.execute("""
            SELECT (SELECT count(*) FROM gold.exercise_progression),
                   (SELECT count(*) FROM gold.workout_duration),
                   (SELECT count(*) FROM gold.publication_state)
        """).fetchone()
        if upstream_counts != (0,) * 9 or gold_counts != (0,) * 3:
            pytest.fail("Gold verification requires initially empty test tables.")
    finally:
        upstream.rollback()
        upstream.close()
        downstream.rollback()
        downstream.close()
    return path


class Campaign:
    """Persist inventoried fictional extraction snapshots through real components."""

    def __init__(self, inventory, fictional):
        """Create independent page identities while preserving synthetic source schemas."""
        self.inventory = inventory
        self.configuration, self.extraction = deepcopy(fictional)
        self.ids = {name: uuid4() for name in self.configuration["sources"]}
        for name, source in self.extraction["sources"].items():
            source["records"][0]["page_id"] = str(self.ids[name])
        entry = self.entry
        entry["properties"]["exercise"]["value"] = [{"id": str(self.ids["exercise"])}]
        entry["properties"]["workout_log"]["value"] = [{"id": str(self.ids["workout_log"])}]
        self.set_pair(60, 8)

    @property
    def entry(self):
        """Return the synthetic record currently edited by the test."""
        return self.extraction["sources"]["exercise_entries"]["records"][0]

    def set_pair(self, weight, reps, set_number=1):
        """Set one synthetic weight/repetition pair without altering source metadata."""
        props = self.entry["properties"]
        props[f"set_{set_number}_weight"]["value"] = weight
        props[f"set_{set_number}_reps"]["value"] = reps

    def persist(self, *, process=True, missing_mapped_pages=(), extra_inventory=None,
                start=None, completed=None, run_id=None):
        """Fsync every page and run identity before Bronze can commit any rows."""
        run_id = run_id or uuid4()
        pages = {name: sorted({record["page_id"] for record in source["records"]})
                 for name, source in self.extraction["sources"].items()}
        for name, extra_pages in (extra_inventory or {}).items():
            pages[name] = sorted(set(pages[name]) | set(extra_pages))
        targets = sorted({target["id"] for record in self.extraction["sources"]["exercise_entries"]["records"]
                          for field in ("exercise", "workout_log")
                          for target in record["properties"][field]["value"]})
        with self.inventory.open("a", encoding="ascii") as inventory:
            inventory.write(json.dumps({"run_id": str(run_id), "pages": pages, "targets": targets},
                                       sort_keys=True) + "\n")
            inventory.flush()
            os.fsync(inventory.fileno())
        if start is None:
            start = BASE + timedelta(seconds=next(CLOCK) * 10)
        if completed is None:
            completed = start + timedelta(seconds=1)
        prepared = bronze.prepare_extraction(self.configuration, self.extraction, run_id,
                                             start, completed)
        if not missing_mapped_pages:
            bronze.persist_run("test", prepared)
        else:
            # D1/D2 need controlled downstream fixtures: the real loader rejects
            # missing mapped times, but mandatory source metadata remains valid.
            connection = verified_connection()
            try:
                connection.execute("INSERT INTO bronze.ingestion_runs "
                    "(run_id, started_at, extraction_completed_at, source_manifest) VALUES (%s, %s, %s, %s)",
                    (prepared.run_id, prepared.started_at, prepared.completed_at,
                     Jsonb(json.loads(prepared.manifest_json))))
                for observation in prepared.observations:
                    payload = json.loads(observation.payload_json)
                    if str(observation.page_id) in missing_mapped_pages:
                        payload["properties"]["created_time"]["value"] = None
                    connection.execute("INSERT INTO bronze.source_records "
                        "(run_id, page_id, source_name, database_id, data_source_id, source_created_at, "
                        "source_last_edited_at, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (prepared.run_id, observation.page_id, observation.source_name,
                         observation.database_id, observation.data_source_id, observation.source_created_at,
                         observation.source_last_edited_at, Jsonb(payload)))
                connection.commit()
            finally:
                connection.close()
        if process:
            assert silver.transform("test") >= 1
        return run_id

    def read(self, query, parameters=(), *, role="gold"):
        """Read committed state from a fresh, independently verified connection."""
        connection = verified_connection(role)
        try:
            return connection.execute(query, parameters).fetchall()
        finally:
            connection.rollback()
            connection.close()

    def snapshot(self):
        """Capture all stored Gold columns and the daily view for rollback checks."""
        tables = ("exercise_progression", "workout_duration", "publication_state",
                  "daily_exercise_progression")
        return {table: sorted(self.read("SELECT * FROM gold." + table), key=repr) for table in tables}


@pytest.fixture
def campaign(clean_campaign, fictional_data, monkeypatch):
    """Verify the identity of every connection opened by real fixture writers."""
    monkeypatch.setattr(bronze, "connect_database", lambda environment: verified_connection())
    monkeypatch.setattr(silver, "connect_database", lambda environment: verified_connection())
    monkeypatch.setattr(gold, "connect_database", lambda environment, role: verified_connection(role))
    return Campaign(clean_campaign, fictional_data)


def assert_publication_metadata(campaign, run_id, published_at):
    """Reconcile each stored metadata field against independent committed reads."""
    source = campaign.read(
        "SELECT started_at, extraction_completed_at FROM bronze.ingestion_runs WHERE run_id = %s",
        (run_id,), role="runtime")
    processed = campaign.read("SELECT processed_at FROM silver.processed_runs WHERE run_id = %s",
                              (run_id,), role="runtime")
    processed_count = campaign.read("SELECT count(*) FROM silver.processed_runs", role="runtime")[0][0]
    progression_count = campaign.read("SELECT count(*) FROM gold.exercise_progression")[0][0]
    duration_count = campaign.read("SELECT count(*) FROM gold.workout_duration")[0][0]
    assert len(source) == len(processed) == 1
    assert campaign.read(
        "SELECT singleton, source_run_id, source_started_at, source_completed_at, "
        "silver_processed_at, processed_run_count, progression_row_count, duration_row_count, published_at "
        "FROM gold.publication_state") == [
            (True, run_id, source[0][0], source[0][1], processed[0][0], processed_count,
             progression_count, duration_count, published_at)]


def publish_with_checked_metadata(campaign, monkeypatch, run_id):
    """Capture PostgreSQL transaction time, then reconcile a successful rebuild."""
    real_connect = gold.connect_database
    transaction_times = []

    class CaptureTransactionTime:
        """Observe the real controller transaction without changing its operations."""
        def __init__(self, connection):
            self.connection = connection

        def execute(self, query, *args, **kwargs):
            result = self.connection.execute(query, *args, **kwargs)
            if query == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ":
                transaction_times.append(self.connection.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0])
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    with monkeypatch.context() as scoped:
        scoped.setattr(gold, "connect_database",
                       lambda *args, **kwargs: CaptureTransactionTime(real_connect(*args, **kwargs)))
        assert gold.publish("test") is True
    assert len(transaction_times) == 1
    assert_publication_metadata(campaign, run_id, transaction_times[0])
    return transaction_times[0]


def test_no_processed_run_cannot_publish_empty_state(campaign):
    """G24: an uninitialized source cannot establish or erase a publication."""
    assert campaign.snapshot() == {"exercise_progression": [], "workout_duration": [],
                                   "publication_state": [], "daily_exercise_progression": []}
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("test")
    assert campaign.snapshot() == {"exercise_progression": [], "workout_duration": [],
                                   "publication_state": [], "daily_exercise_progression": []}

def test_first_publication_failure_and_retry(campaign, monkeypatch):
    """An aborted initial rebuild leaves all reporting objects empty until retry."""
    run_id = campaign.persist()
    real_connect = gold.connect_database
    injected = []

    class FailingFirstPublish:
        """Inject a PostgreSQL error only after the actual publication writes."""
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args, **kwargs):
            result = self.connection.execute(sql, *args, **kwargs)
            if isinstance(sql, str) and "gold.exercise_progression" in sql and "DELETE FROM" in sql.upper():
                injected.append(True)
                self.connection.execute("SELECT 1 / 0")
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(gold, "connect_database", lambda *args, **kwargs: FailingFirstPublish(real_connect(*args, **kwargs)))
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("test")
    assert injected == [True]
    assert campaign.snapshot() == {"exercise_progression": [], "workout_duration": [],
                                   "publication_state": [], "daily_exercise_progression": []}
    monkeypatch.setattr(gold, "connect_database", real_connect)
    publish_with_checked_metadata(campaign, monkeypatch, run_id)
    assert campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("60"), Decimal("8"))]

def test_pending_silver_blocks_publication_and_preserves_gold(campaign):
    """G21: a committed unprocessed Bronze run must not change publication state."""
    campaign.persist()
    gold.publish("test")
    before = campaign.snapshot()
    campaign.persist(process=False)
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("test")
    assert campaign.snapshot() == before
    assert silver.transform("test") >= 1


def test_paired_sets_ranking_and_reporting_dates(campaign):
    """G01-G06, G10, G16: rank complete pairs and retain their precise lineage."""
    campaign.set_pair(60, 12)
    campaign.set_pair(62.5, 8, 2)
    campaign.entry["properties"]["set_3_weight"]["value"] = 999
    campaign.entry["properties"]["set_3_reps"]["value"] = 99
    session = campaign.extraction["sources"]["workout_log"]["records"][0]
    session["properties"]["created_time"]["value"] = "2026-01-04T16:30:00Z"
    run_id = campaign.persist()
    gold.publish("test")
    rows = campaign.read("SELECT weight_kg, reps, winning_entry_id, winning_set_number, "
                         "measurement_version, measurement_run_id, reporting_date, week_start "
                         "FROM gold.exercise_progression WHERE workout_session_id = %s AND exercise_id = %s",
                         (campaign.ids["workout_log"], campaign.ids["exercise"]))
    assert rows == [(Decimal("62.5"), Decimal("8"), campaign.ids["exercise_entries"], 2,
                     1, run_id, datetime(2026, 1, 5).date(), datetime(2026, 1, 5).date())]
    daily = campaign.read("SELECT count(*) FROM gold.daily_exercise_progression "
                          "WHERE exercise_id = %s AND reporting_date = DATE '2026-01-05'",
                          (campaign.ids["exercise"],))
    assert daily == [(1,)]


def test_duration_counts_distinct_entries_and_preserves_incomplete_measurements(campaign):
    """G08-G09: duration comes from entry timestamps even when a pair is incomplete."""
    campaign.set_pair(None, 8)
    duplicate = deepcopy(campaign.entry)
    duplicate["page_id"] = str(uuid4())
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-02T00:00:00Z"
    duplicate["properties"]["created_time"]["value"] = "2026-01-02T00:05:00Z"
    campaign.extraction["sources"]["exercise_entries"]["records"].append(duplicate)
    campaign.persist()
    gold.publish("test")
    rows = campaign.read("SELECT eligible_entry_count, timestamped_entry_count, duration_seconds, duration_status "
                         "FROM gold.workout_duration WHERE workout_session_id = %s", (campaign.ids["workout_log"],))
    assert rows == [(2, 2, Decimal("300"), "VALID")]
    assert campaign.read("SELECT count(*) FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(0,)]


def test_actual_controller_rollback_retry_and_complete_noop(campaign, monkeypatch):
    """G12-G16, G26, G29 and R2/R3: real writes roll back before a successful retry."""
    # A second, lower-weight entry makes a timestamp correction change duration
    # independently of the entry that wins progression.
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-02T00:00:00Z"
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    other["properties"]["set_1_weight"]["value"] = 20
    other["properties"]["created_time"]["value"] = "2026-01-02T00:05:00Z"
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    initial_run = campaign.persist()
    publish_with_checked_metadata(campaign, monkeypatch, initial_run)
    before = campaign.snapshot()
    assert campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("60"), Decimal("8"))]
    assert campaign.read("SELECT duration_seconds FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("300"),)]
    campaign.set_pair(62.5, 8)
    other["properties"]["created_time"]["value"] = "2026-01-02T00:10:00Z"
    corrected_run = campaign.persist()
    assert campaign.snapshot() == before
    upstream_tables = ("bronze.ingestion_runs", "bronze.source_records", "silver.exercises",
                       "silver.workout_sessions", "silver.exercise_entries", "silver.measurement_versions",
                       "silver.relationship_history", "silver.validation_issues", "silver.processed_runs")

    def upstream_snapshot():
        """Read every upstream table independently after the correction."""
        return {table: sorted(campaign.read("SELECT * FROM " + table, role="runtime"), key=repr)
                for table in upstream_tables}

    corrected_upstream = upstream_snapshot()
    versions_before = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) "
                                    "ORDER BY entry_id, version_number",
                                    (campaign.ids["exercise_entries"], UUID(other["page_id"])), role="runtime")
    assert len(versions_before) == 3
    assert campaign.read("SELECT set_1_weight, set_1_reps FROM silver.measurement_versions "
                         "WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],), role="runtime") == [
                             (Decimal("60"), Decimal("8")), (Decimal("62.5"), Decimal("8"))]
    real_connect = gold.connect_database
    hit = []

    class FaultAfterWrites:
        """Delegate to PostgreSQL, then deliberately abort after publication SQL writes."""
        def __init__(self, connection):
            self.connection = connection

        def execute(self, query, *args, **kwargs):
            result = self.connection.execute(query, *args, **kwargs)
            # Identify the actual reviewed publication SQL rather than a preflight query.
            if isinstance(query, str) and "gold.exercise_progression" in query and "DELETE FROM" in query.upper():
                assert self.connection.execute(
                    "SELECT weight_kg, reps FROM gold.exercise_progression "
                    "WHERE workout_session_id = %s AND exercise_id = %s",
                    (campaign.ids["workout_log"], campaign.ids["exercise"])).fetchall() == [
                        (Decimal("62.5"), Decimal("8"))]
                assert self.connection.execute(
                    "SELECT duration_seconds FROM gold.workout_duration WHERE workout_session_id = %s",
                    (campaign.ids["workout_log"],)).fetchall() == [(Decimal("600"),)]
                assert self.connection.execute("SELECT source_run_id FROM gold.publication_state").fetchall() == [
                    (corrected_run,)]
                hit.append(True)
                self.connection.execute("SELECT 1 / 0")
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(gold, "connect_database", lambda *args, **kwargs: FaultAfterWrites(real_connect(*args, **kwargs)))
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("test")
    assert hit == [True]
    assert campaign.snapshot() == before
    assert upstream_snapshot() == corrected_upstream
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) "
                         "ORDER BY entry_id, version_number",
                         (campaign.ids["exercise_entries"], UUID(other["page_id"])), role="runtime") == versions_before
    assert campaign.read("SELECT created_time FROM silver.exercise_entries WHERE page_id = %s",
                         (UUID(other["page_id"]),), role="runtime") == [
                             (datetime(2026, 1, 2, 0, 10, tzinfo=timezone.utc),)]
    monkeypatch.setattr(gold, "connect_database", real_connect)
    published_at = publish_with_checked_metadata(campaign, monkeypatch, corrected_run)
    result = campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression "
                           "WHERE workout_session_id = %s AND exercise_id = %s",
                           (campaign.ids["workout_log"], campaign.ids["exercise"]))
    assert result == [(Decimal("62.5"), Decimal("8"))]
    assert campaign.read("SELECT duration_seconds FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("600"),)]
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) "
                         "ORDER BY entry_id, version_number",
                         (campaign.ids["exercise_entries"], UUID(other["page_id"])), role="runtime") == versions_before
    final = campaign.snapshot()
    assert gold.publish("test") is False
    assert campaign.snapshot() == final
    assert_publication_metadata(campaign, corrected_run, published_at)

@pytest.mark.parametrize("first,second,third,expected", [
    ((60, 10), (65, 6), (None, None), (65, 6, 2)),
    ((30, 8), (27.5, 12), (None, None), (30, 8, 1)),
    ((62.5, 8), (60, 10), (None, None), (62.5, 8, 1)),
    ((65, 10), (67.5, 5), (None, None), (67.5, 5, 2)),
    ((65, 6), (65, 9), (None, None), (65, 9, 2)),
    ((67.5, 8), (67.5, 5), (None, None), (67.5, 8, 1)),
    ((70, None), (65, 8), (None, None), (65, 8, 2)),
    ((60, 10), (None, 12), (None, None), (60, 10, 1)),
    ((60, 10), (65, 6), (72.5, 4), (65, 6, 2)),
    ((70, None), (None, 8), (65, 10), None),
    ((0, 8), (None, None), (None, None), (0, 8, 1)),
    ((60, 8), (60, 8), (None, None), (60, 8, 1)),
])
def test_progression_approved_individual_cases(campaign, first, second, third, expected):
    """E1-E6, E8-E11: independently specified set-pair and tie expectations."""
    for index, values in enumerate((first, second, third), start=1):
        campaign.set_pair(*values, set_number=index)
    campaign.persist()
    gold.publish("test")
    rows = campaign.read("SELECT weight_kg, reps, winning_set_number FROM gold.exercise_progression "
                         "WHERE workout_session_id = %s AND exercise_id = %s",
                         (campaign.ids["workout_log"], campaign.ids["exercise"]))
    if expected is None:
        assert rows == []
    else:
        assert rows == [(Decimal(str(expected[0])), Decimal(str(expected[1])), expected[2])]


@pytest.mark.parametrize("seconds,status,expected", [
    (0, "SUSPECT_TIMESTAMP", None),
    (299, "SUSPECT_TIMESTAMP", None),
    (299.999999, "SUSPECT_TIMESTAMP", None),
    (300, "VALID", Decimal("300")),
    (1800, "VALID", Decimal("1800")),
    (36000, "VALID", Decimal("36000")),
    (36000.000001, "INVALID", None),
    (36001, "INVALID", None),
])
def test_duration_classification_including_fractional_boundaries(campaign, seconds, status, expected):
    """D3-D8: threshold comparisons use exact elapsed time, not rounded display."""
    duplicate = deepcopy(campaign.entry)
    duplicate["page_id"] = str(uuid4())
    start = datetime(2026, 1, 5, 23, 50, tzinfo=timezone.utc)
    campaign.entry["properties"]["created_time"]["value"] = start.isoformat()
    duplicate["properties"]["created_time"]["value"] = (start + timedelta(seconds=seconds)).isoformat()
    campaign.extraction["sources"]["exercise_entries"]["records"].append(duplicate)
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT eligible_entry_count, timestamped_entry_count, duration_status, duration_seconds "
                         "FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(2, 2, status, expected)]


def test_competing_entries_tie_break_and_multiple_exercises(campaign):
    """E7/G01/G04/G07: preserve pair grain and deterministic entry ties."""
    extra = deepcopy(campaign.entry)
    extra["page_id"] = str(uuid4())
    campaign.set_pair(40, 8)
    campaign.set_pair(37.5, 12, 2)
    extra["properties"]["set_1_weight"]["value"] = 40
    extra["properties"]["set_1_reps"]["value"] = 10
    extra["properties"]["set_2_weight"]["value"] = 35
    extra["properties"]["set_2_reps"]["value"] = 15
    exercise = deepcopy(campaign.extraction["sources"]["exercise"]["records"][0])
    exercise["page_id"] = str(uuid4())
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    other["properties"]["exercise"]["value"] = [{"id": exercise["page_id"]}]
    campaign.extraction["sources"]["exercise_entries"]["records"].extend([extra, other])
    campaign.extraction["sources"]["exercise"]["records"].append(exercise)
    campaign.persist()
    gold.publish("test")
    rows = campaign.read("SELECT exercise_id, weight_kg, reps, winning_entry_id FROM gold.exercise_progression "
                         "WHERE workout_session_id = %s ORDER BY exercise_id", (campaign.ids["workout_log"],))
    assert len(rows) == 2
    assert (campaign.ids["exercise"], Decimal("40"), Decimal("10"),
            UUID(extra["page_id"])) in rows


def test_invalid_correction_and_completed_only_change(campaign):
    """N1/N2/N4: rejected values preserve accepted history and completion is not a filter."""
    campaign.set_pair(100, 5)
    campaign.persist()
    gold.publish("test")
    campaign.set_pair(90, 5)
    campaign.persist()
    gold.publish("test")
    campaign.set_pair(-1, 5)
    campaign.entry["properties"]["completed"]["value"] = True
    rejected_run = campaign.persist()
    gold.publish("test")
    assert ("invalid_measurement",) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (rejected_run, campaign.ids["exercise_entries"]), role="runtime")
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (rejected_run, campaign.ids["exercise_entries"]), role="runtime") == [(campaign.entry,)]
    assert campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("90"), Decimal("5"))]
    rows = campaign.read("SELECT set_1_weight, set_1_reps FROM silver.measurement_versions "
                         "WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],), role="runtime")
    assert rows == [(Decimal("100"), Decimal("5")), (Decimal("90"), Decimal("5"))]


def test_lock_contention_and_release(campaign):
    """G17/G30: both real controllers refuse the same held session advisory lock."""
    campaign.persist()
    held = verified_connection("gold")
    try:
        assert held.execute("SELECT pg_try_advisory_lock(%s, %s)", (717028, 20)).fetchone() == (True,)
        held.commit()
        with pytest.raises(gold.GoldPublicationError):
            gold.publish("test")
        with pytest.raises(silver.SilverTransformError):
            silver.transform("test")
    finally:
        held.execute("SELECT pg_advisory_unlock(%s, %s)", (717028, 20))
        held.close()
    gold.publish("test")
    assert silver.transform("test") == 0

@pytest.mark.parametrize("missing_count", [1, 2])
def test_missing_entry_timestamps_are_preserved_downstream(campaign, missing_count):
    """D1/D2: directly seeded downstream fixtures do not weaken loader requirements."""
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    missing = [other["page_id"]]
    if missing_count == 2:
        missing.append(str(campaign.ids["exercise_entries"]))
    campaign.persist(missing_mapped_pages=missing)
    gold.publish("test")
    assert campaign.read("SELECT eligible_entry_count, timestamped_entry_count, duration_status, duration_seconds "
                         "FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(2, 2 - missing_count, "INSUFFICIENT_DATA", None)]


def test_missing_session_reporting_date_preserves_session_rows(campaign):
    """G25: downstream missing mapped date never creates an invented daily group."""
    campaign.persist(missing_mapped_pages=[str(campaign.ids["workout_log"])])
    gold.publish("test")
    session = campaign.ids["workout_log"]
    assert campaign.read("SELECT reporting_date, week_start FROM gold.exercise_progression "
                         "WHERE workout_session_id = %s", (session,)) == [(None, None)]
    assert campaign.read("SELECT reporting_date, week_start FROM gold.workout_duration "
                         "WHERE workout_session_id = %s", (session,)) == [(None, None)]
    assert campaign.read("SELECT count(*) FROM gold.daily_exercise_progression "
                         "WHERE workout_session_id = %s", (session,)) == [(0,)]


@pytest.mark.parametrize("relation,reason", [
    ([], "workout_relation_missing"),
    ([{"id": "99999999-9999-4999-8999-999999999999"}], "workout_relation_unresolved"),
])
def test_missing_or_unresolved_session_link_excluded(campaign, relation, reason):
    """N5/N6: flag and retain bad links while processing another valid entry."""
    valid = deepcopy(campaign.entry)
    valid["page_id"] = str(uuid4())
    campaign.entry["properties"]["workout_log"]["value"] = relation
    campaign.extraction["sources"]["exercise_entries"]["records"].append(valid)
    run_id = campaign.persist()
    gold.publish("test")
    entry_id = campaign.ids["exercise_entries"]
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (run_id, entry_id), role="runtime") == [(campaign.entry,)]
    assert (reason,) in campaign.read("SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
                                      (run_id, entry_id), role="runtime")
    assert campaign.read("SELECT count(*) FROM gold.exercise_progression WHERE winning_entry_id = %s",
                         (entry_id,)) == [(0,)]
    assert campaign.read("SELECT winning_entry_id FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(UUID(valid["page_id"]),)]
    assert campaign.read("SELECT eligible_entry_count FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(1,)]

def test_empty_extraction_clears_stale_results(campaign, monkeypatch):
    """G23: a processed complete empty extraction can publish empty reports."""
    campaign.persist()
    gold.publish("test")
    for source in campaign.extraction["sources"].values():
        source["records"] = []
    empty_run = campaign.persist()
    publish_with_checked_metadata(campaign, monkeypatch, empty_run)
    assert campaign.read("SELECT count(*) FROM gold.exercise_progression") == [(0,)]
    assert campaign.read("SELECT count(*) FROM gold.workout_duration") == [(0,)]
    assert campaign.read("SELECT progression_row_count, duration_row_count FROM gold.publication_state") == [(0, 0)]


@pytest.mark.parametrize("column,expression", [
    ("source_started_at", "source_started_at - interval '1 second'"),
    ("source_completed_at", "source_completed_at + interval '1 second'"),
    ("silver_processed_at", "silver_processed_at + interval '1 second'"),
    ("processed_run_count", "processed_run_count + 1"),
    ("progression_row_count", "progression_row_count + 1"),
    ("duration_row_count", "duration_row_count + 1"),
])
def test_inconsistent_publication_metadata_is_rejected_and_restored(campaign, column, expression):
    """Each corrupted metadata field must fail closed without changing Gold."""
    campaign.persist()
    gold.publish("test")
    original = campaign.snapshot()
    connection = verified_connection("gold")
    changed = None
    prior = None
    try:
        prior = connection.execute("SELECT " + column + " FROM gold.publication_state WHERE singleton").fetchone()[0]
        changed = connection.execute("UPDATE gold.publication_state SET " + column + " = " + expression +
                                     " WHERE singleton RETURNING " + column).fetchone()[0]
        connection.commit()
        corrupt = campaign.snapshot()
        with pytest.raises(gold.GoldPublicationError):
            gold.publish("test")
        assert campaign.snapshot() == corrupt
    finally:
        if changed is not None:
            # Restore only this fixture's exact changed value, even on assertion failure.
            restored = connection.execute("UPDATE gold.publication_state SET " + column +
                                          " = %s WHERE singleton AND " + column +
                                          " IS NOT DISTINCT FROM %s RETURNING singleton", (prior, changed)).fetchall()
            assert restored == [(True,)]
            connection.commit()
        connection.close()
    assert campaign.snapshot() == original


def test_latest_source_uses_completion_start_and_uuid_order(campaign, monkeypatch):
    """Prove all three independently specified chronological ordering keys."""
    base = BASE + timedelta(seconds=next(CLOCK) * 10)
    first, second = sorted((uuid4(), uuid4()))
    campaign.persist(start=base, completed=base + timedelta(seconds=3))
    later_start = campaign.persist(start=base + timedelta(seconds=1),
                                   completed=base + timedelta(seconds=3), run_id=first)
    publish_with_checked_metadata(campaign, monkeypatch, later_start)
    higher_uuid = campaign.persist(start=base + timedelta(seconds=1),
                                   completed=base + timedelta(seconds=3), run_id=second)
    publish_with_checked_metadata(campaign, monkeypatch, higher_uuid)
    later_completion = campaign.persist(start=base, completed=base + timedelta(seconds=4))
    publish_with_checked_metadata(campaign, monkeypatch, later_completion)

@pytest.mark.parametrize("statement", [
    "INSERT INTO bronze.ingestion_runs DEFAULT VALUES",
    "UPDATE bronze.ingestion_runs SET started_at = started_at",
    "DELETE FROM silver.exercise_entries",
    "CREATE TABLE gold.fictional_privilege_probe (id integer)",
    "TRUNCATE gold.exercise_progression",
])
def test_gold_runtime_denies_unapproved_operations(campaign, statement):
    """G18/G28: check actual SQLSTATE inside a rollback-protected savepoint."""
    connection = verified_connection("gold")
    try:
        connection.execute("SAVEPOINT privilege_probe")
        with pytest.raises(psycopg.Error) as rejected:
            connection.execute(statement)
        assert getattr(rejected.value, "sqlstate", None) == "42501"
        connection.execute("ROLLBACK TO SAVEPOINT privilege_probe")
    finally:
        connection.rollback()
        connection.close()


def test_existing_runtime_cannot_modify_gold(campaign):
    """G28: the existing ingestion identity cannot write reporting objects."""
    connection = verified_connection()
    try:
        connection.execute("SAVEPOINT privilege_probe")
        with pytest.raises(psycopg.Error) as rejected:
            connection.execute("DELETE FROM gold.exercise_progression")
        assert getattr(rejected.value, "sqlstate", None) == "42501"
        connection.execute("ROLLBACK TO SAVEPOINT privilege_probe")
    finally:
        connection.rollback()
        connection.close()


def test_effective_privilege_matrix_and_direct_acls(campaign):
    """Check both runtime identities against independent per-object grants.

    Catalog ACL comparisons catch delegation and unexpected direct grants;
    effective checks separately catch access obtained through membership.
    """
    bronze_tables = ("ingestion_runs", "source_records")
    silver_tables = ("exercises", "workout_sessions", "exercise_entries", "measurement_versions",
                     "relationship_history", "validation_issues", "processed_runs")
    gold_tables = ("exercise_progression", "workout_duration", "publication_state",
                   "daily_exercise_progression")
    privileges = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")
    owner = "gym_v2_test_owner"
    pipeline = "gym_v2_test_runtime"
    publisher = "gym_v2_test_gold_runtime"
    expected = {("bronze", name): {pipeline: {"SELECT", "INSERT"}, publisher: {"SELECT"}}
                for name in bronze_tables}
    for name in silver_tables:
        pipeline_rights = {"SELECT", "INSERT"}
        if name in ("exercises", "workout_sessions", "exercise_entries"):
            pipeline_rights.add("UPDATE")
        publisher_rights = set() if name in ("relationship_history", "validation_issues") else {"SELECT"}
        expected[("silver", name)] = {pipeline: pipeline_rights, publisher: publisher_rights}
    for name in gold_tables:
        rights = {"SELECT"}
        if name in ("exercise_progression", "workout_duration"):
            rights |= {"INSERT", "DELETE"}
        elif name == "publication_state":
            rights |= {"INSERT", "UPDATE"}
        expected[("gold", name)] = {pipeline: set(), publisher: rights}

    connection = verified_connection("gold")
    try:
        # Query catalog OIDs so the existing runtime need not have schema USAGE
        # merely to name a Gold relation in a privilege inquiry.
        objects = connection.execute("""
            SELECT n.nspname, c.relname, c.oid FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('bronze', 'silver', 'gold')
              AND c.relkind IN ('r', 'v')
        """).fetchall()
        object_ids = {(schema, name): oid for schema, name, oid in objects}
        assert set(object_ids) == set(expected)

        for role in (pipeline, publisher):
            for (schema, name), oid in object_ids.items():
                for privilege in privileges:
                    effective, delegable = connection.execute(
                        "SELECT has_table_privilege(%s, %s::oid, %s), "
                        "has_table_privilege(%s, %s::oid, %s)",
                        (role, oid, privilege, role, oid, privilege + " WITH GRANT OPTION"),
                    ).fetchone()
                    assert effective == (privilege in expected[(schema, name)][role])
                    assert delegable is False
            for schema in ("bronze", "silver", "gold"):
                usage, create, delegate_usage, delegate_create = connection.execute(
                    "SELECT has_schema_privilege(%s, %s, 'USAGE'), "
                    "has_schema_privilege(%s, %s, 'CREATE'), "
                    "has_schema_privilege(%s, %s, 'USAGE WITH GRANT OPTION'), "
                    "has_schema_privilege(%s, %s, 'CREATE WITH GRANT OPTION')",
                    (role, schema) * 4,
                ).fetchone()
                assert usage == (role == publisher or schema != "gold")
                assert (create, delegate_usage, delegate_create) == (False, False, False)

            for database in ("gym_v2_test", "gym_v2_dev"):
                connect, delegate_connect, create, temporary = connection.execute(
                    "SELECT has_database_privilege(%s, %s, 'CONNECT'), "
                    "has_database_privilege(%s, %s, 'CONNECT WITH GRANT OPTION'), "
                    "has_database_privilege(%s, %s, 'CREATE'), "
                    "has_database_privilege(%s, %s, 'TEMPORARY')",
                    (role, database) * 4,
                ).fetchone()
                assert connect == (database == "gym_v2_test")
                assert delegate_connect is False
                if role == publisher or database == "gym_v2_test":
                    assert (create, temporary) == (False, False)
            assert connection.execute(
                "SELECT pg_has_role(%s, 'gym_v2_test_owner', 'MEMBER'), "
                "pg_has_role(%s, 'gym_v2_dev_owner', 'MEMBER')", (role, role)
            ).fetchone() == (False, False)

        for role in (pipeline, publisher):
            assert connection.execute("""
                SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls,
                       EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid OR m.roleid = r.oid)
                FROM pg_roles r WHERE rolname = %s
            """, (role,)).fetchone() == (True, False, False, False, False, False, False)

        # Compare every direct application-object ACL, including its grantor,
        # with independently listed roles; PUBLIC and grant options cannot hide.
        actual_acls = set(connection.execute("""
            SELECT n.nspname::text, n.nspname::text, coalesce(g.rolname::text, 'PUBLIC'),
                   pg_get_userbyid(a.grantor)::text, a.privilege_type, a.is_grantable
            FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
            LEFT JOIN pg_roles g ON g.oid = a.grantee
            WHERE n.nspname IN ('bronze', 'silver', 'gold')
            UNION ALL
            SELECT n.nspname::text, c.relname::text, coalesce(g.rolname::text, 'PUBLIC'),
                   pg_get_userbyid(a.grantor)::text, a.privilege_type, a.is_grantable
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
                 LATERAL aclexplode(coalesce(c.relacl, acldefault(
                     CASE WHEN c.relkind = 'S' THEN 'S'::"char" ELSE 'r'::"char" END, c.relowner))) a
            LEFT JOIN pg_roles g ON g.oid = a.grantee
            WHERE n.nspname IN ('bronze', 'silver', 'gold')
              AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
        """).fetchall())
        expected_acls = set()
        for schema in ("bronze", "silver", "gold"):
            for privilege in ("USAGE", "CREATE"):
                expected_acls.add((schema, schema, owner, owner, privilege, False))
            for role in (pipeline, publisher):
                if role == publisher or schema != "gold":
                    expected_acls.add((schema, schema, role, owner, "USAGE", False))
        for (schema, name), roles in expected.items():
            for privilege in privileges:
                expected_acls.add((schema, name, owner, owner, privilege, False))
            for role, rights in roles.items():
                for privilege in rights:
                    expected_acls.add((schema, name, role, owner, privilege, False))
        # Reporting access is optional before Issue 26 setup. If its local
        # CONNECT grant exists, require exactly the independently approved ACL.
        reporting = "gym_v2_test_reporting"
        reporting_configured = connection.execute("""
            SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)
                THEN has_database_privilege(%s, 'gym_v2_test', 'CONNECT')
                ELSE false END
        """, (reporting, reporting)).fetchone()[0]
        if reporting_configured:
            expected_acls.add(("gold", "gold", reporting, owner, "USAGE", False))
            for name in ("daily_exercise_progression", "workout_duration", "publication_state"):
                expected_acls.add(("gold", name, reporting, owner, "SELECT", False))
        assert actual_acls == expected_acls
        assert connection.execute("""
            SELECT count(*) FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('bronze', 'silver', 'gold') AND a.attnum > 0 AND a.attacl IS NOT NULL
        """).fetchone() == (0,)

        # Scope database ACL assertions to this Gold role: other legitimate
        # database grantees are outside the approved application-object matrix.
        assert connection.execute("""
            SELECT d.datname::text, a.privilege_type, a.is_grantable, a.grantor = d.datdba
            FROM pg_database d,
                 LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
            JOIN pg_roles g ON g.oid = a.grantee
            WHERE d.datname IN ('gym_v2_test', 'gym_v2_dev') AND g.rolname = %s
        """, (publisher,)).fetchall() == [("gym_v2_test", "CONNECT", False, True)]
    finally:
        connection.rollback()
        connection.close()


def test_permission_denials_use_valid_rollback_protected_operations(campaign):
    """Prove denied writes and reads with SQLSTATE 42501 and no lasting changes."""
    probes = {
        "gold": [
            "INSERT INTO bronze.ingestion_runs SELECT * FROM bronze.ingestion_runs WHERE FALSE",
            "INSERT INTO bronze.source_records SELECT * FROM bronze.source_records WHERE FALSE",
            "UPDATE bronze.ingestion_runs SET started_at = started_at WHERE FALSE",
            "UPDATE bronze.source_records SET page_id = page_id WHERE FALSE",
            "DELETE FROM bronze.ingestion_runs WHERE FALSE",
            "DELETE FROM bronze.source_records WHERE FALSE",
            "INSERT INTO silver.exercises SELECT * FROM silver.exercises WHERE FALSE",
            "UPDATE silver.exercises SET page_id = page_id WHERE FALSE",
            "DELETE FROM silver.exercises WHERE FALSE",
            "SELECT * FROM silver.relationship_history WHERE FALSE",
            "SELECT * FROM silver.validation_issues WHERE FALSE",
            "UPDATE gold.exercise_progression SET weight_kg = weight_kg WHERE FALSE",
            "UPDATE gold.workout_duration SET duration_status = duration_status WHERE FALSE",
            "DELETE FROM gold.publication_state WHERE FALSE",
            "TRUNCATE gold.exercise_progression",
            "TRUNCATE gold.workout_duration",
            "TRUNCATE gold.publication_state",
            "CREATE TABLE gold.fictional_privilege_probe (id integer)",
            "ALTER TABLE gold.exercise_progression ADD COLUMN fictional_privilege_probe integer",
            "DROP TABLE gold.exercise_progression",
        ],
        "runtime": [
            "SELECT * FROM gold.exercise_progression WHERE FALSE",
            "INSERT INTO gold.exercise_progression SELECT * FROM gold.exercise_progression WHERE FALSE",
            "UPDATE gold.exercise_progression SET weight_kg = weight_kg WHERE FALSE",
            "DELETE FROM gold.exercise_progression WHERE FALSE",
            "CREATE TABLE gold.fictional_privilege_probe (id integer)",
        ],
    }
    for role, statements in probes.items():
        connection = verified_connection(role)
        try:
            for statement in statements:
                connection.execute("SAVEPOINT permission_probe")
                try:
                    with pytest.raises(psycopg.Error) as error:
                        connection.execute(statement)
                    assert error.value.sqlstate == "42501"
                finally:
                    # A surprising success is rolled back before the test fails.
                    connection.execute("ROLLBACK TO SAVEPOINT permission_probe")
                    connection.execute("RELEASE SAVEPOINT permission_probe")
        finally:
            connection.rollback()
            connection.close()


def test_daily_winner_preserves_sessions_and_is_timezone_independent(campaign):
    """G11/P3/P5: the daily view ranks paired values without collapsing session rows."""
    campaign.set_pair(60, 10)
    campaign.set_pair(None, None, 2)
    first_session = campaign.extraction["sources"]["workout_log"]["records"][0]
    first_session["properties"]["created_time"]["value"] = "2026-01-09T02:00:00Z"
    second_session = deepcopy(first_session)
    second_session["page_id"] = str(uuid4())
    second_session["properties"]["created_time"]["value"] = "2026-01-09T03:00:00Z"
    second_entry = deepcopy(campaign.entry)
    second_entry["page_id"] = str(uuid4())
    second_entry["properties"]["workout_log"]["value"] = [{"id": second_session["page_id"]}]
    second_entry["properties"]["set_1_weight"]["value"] = 62.5
    second_entry["properties"]["set_1_reps"]["value"] = 5
    campaign.extraction["sources"]["workout_log"]["records"].append(second_session)
    campaign.extraction["sources"]["exercise_entries"]["records"].append(second_entry)
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression WHERE exercise_id = %s "
                         "ORDER BY weight_kg", (campaign.ids["exercise"],)) == [
                             (Decimal("60"), Decimal("10")), (Decimal("62.5"), Decimal("5"))]
    expected = [(Decimal("62.5"), Decimal("5"))]
    query = "SELECT weight_kg, reps FROM gold.daily_exercise_progression WHERE exercise_id = %s"
    connection = verified_connection("gold")
    try:
        for zone in ("UTC", "America/Los_Angeles", "Asia/Manila"):
            connection.execute("SELECT set_config('TimeZone', %s, true)", (zone,))
            assert connection.execute(query, (campaign.ids["exercise"],)).fetchall() == expected
    finally:
        connection.rollback()
        connection.close()


def test_publishing_preserves_complete_upstream_tables(campaign):
    """G19: compare every Bronze and Silver column before and after publication."""
    campaign.persist()
    names = ("bronze.ingestion_runs", "bronze.source_records", "silver.exercises",
             "silver.workout_sessions", "silver.exercise_entries", "silver.measurement_versions",
             "silver.relationship_history", "silver.validation_issues", "silver.processed_runs")

    def snapshot():
        """Use independent runtime connections and stable comparison ordering."""
        return {name: sorted(campaign.read("SELECT * FROM " + name, role="runtime"), key=repr) for name in names}

    before = snapshot()
    gold.publish("test")
    assert snapshot() == before


def test_philippine_week_boundaries_and_daily_tie_under_nonlocal_timezone(campaign, monkeypatch):
    """P2/P3: compare both midnight endpoints and equal-weight paired repetitions."""
    campaign.set_pair(60, 8)
    campaign.set_pair(None, None, 2)
    sessions = campaign.extraction["sources"]["workout_log"]["records"]
    entries = campaign.extraction["sources"]["exercise_entries"]["records"]
    sessions[0]["properties"]["created_time"]["value"] = "2026-01-04T15:59:00Z"
    for moment, repetitions in (("2026-01-04T16:00:00Z", 8), ("2026-01-04T16:01:00Z", 10)):
        session = deepcopy(sessions[0])
        session["page_id"] = str(uuid4())
        session["properties"]["created_time"]["value"] = moment
        entry = deepcopy(entries[0])
        entry["page_id"] = str(uuid4())
        entry["properties"]["workout_log"]["value"] = [{"id": session["page_id"]}]
        entry["properties"]["set_1_reps"]["value"] = repetitions
        sessions.append(session)
        entries.append(entry)
    campaign.persist()

    def nonlocal_connection(environment, role):
        """Set the publishing session's timezone before its lock and snapshot."""
        connection = verified_connection(role)
        connection.execute("SET TIME ZONE 'America/Los_Angeles'")
        return connection

    monkeypatch.setattr(gold, "connect_database", nonlocal_connection)
    gold.publish("test")
    rows = campaign.read("SELECT reporting_date, week_start, weight_kg, reps FROM gold.exercise_progression "
                         "WHERE exercise_id = %s ORDER BY reporting_date, reps", (campaign.ids["exercise"],))
    sunday = datetime(2026, 1, 4).date()
    monday = datetime(2026, 1, 5).date()
    prior_monday = datetime(2025, 12, 29).date()
    assert rows == [(sunday, prior_monday, Decimal("60"), Decimal("8")),
                    (monday, monday, Decimal("60"), Decimal("8")),
                    (monday, monday, Decimal("60"), Decimal("10"))]
    assert campaign.read("SELECT reporting_date, weight_kg, reps FROM gold.daily_exercise_progression "
                         "WHERE exercise_id = %s ORDER BY reporting_date", (campaign.ids["exercise"],)) == [
                             (sunday, Decimal("60"), Decimal("8")), (monday, Decimal("60"), Decimal("10"))]


def test_completed_only_change_does_not_add_measurement_version(campaign):
    """N4: a checkbox-only source correction leaves the analytical result unchanged."""
    campaign.persist()
    gold.publish("test")
    before = campaign.snapshot()
    versions = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s "
                             "ORDER BY version_number", (campaign.ids["exercise_entries"],), role="runtime")
    campaign.entry["properties"]["completed"]["value"] = True
    completed_run = campaign.persist()
    gold.publish("test")
    assert ("invalid_measurement",) not in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (completed_run, campaign.ids["exercise_entries"]), role="runtime")
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (completed_run, campaign.ids["exercise_entries"]), role="runtime") == [(campaign.entry,)]
    after = campaign.snapshot()
    for table in ("exercise_progression", "workout_duration", "daily_exercise_progression"):
        assert after[table] == before[table]
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],), role="runtime") == versions


def test_two_actual_gold_publishers_and_silver_contend(campaign, monkeypatch):
    """G17/G30: a live Gold controller excludes a second Gold and Silver controller."""
    campaign.persist()
    locked = threading.Event()
    release = threading.Event()
    outcome = []
    real_connect = gold.connect_database

    class PausedLock:
        """Pause the first real controller immediately after it acquires its lock."""
        def __init__(self, connection):
            self.connection = connection

        def execute(self, sql, *args, **kwargs):
            result = self.connection.execute(sql, *args, **kwargs)
            if "pg_try_advisory_lock" in sql:
                locked.set()
                if not release.wait(10):
                    raise RuntimeError("Synthetic test barrier timed out.")
            return result

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def connect(environment, role):
        """Wrap only the first controller's verified Gold connection."""
        connection = real_connect(environment, role)
        return PausedLock(connection) if threading.current_thread().name == "gold-first" else connection

    def first():
        """Capture completion or failure so the main thread can assert it."""
        try:
            outcome.append(gold.publish("test"))
        except Exception as error:
            outcome.append(error)

    monkeypatch.setattr(gold, "connect_database", connect)
    worker = threading.Thread(target=first, name="gold-first")
    worker.start()
    try:
        assert locked.wait(10)
        with pytest.raises(gold.GoldPublicationError):
            gold.publish("test")
        with pytest.raises(silver.SilverTransformError):
            silver.transform("test")
    finally:
        release.set()
        worker.join(15)
    assert not worker.is_alive()
    assert outcome == [True]
    assert gold.publish("test") is False

def test_exact_entry_tie_uses_lowest_uuid(campaign):
    """G04: tied entries choose the lower identity independently of source order."""
    campaign.set_pair(60, 8)
    campaign.set_pair(None, None, 2)
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    campaign.extraction["sources"]["exercise_entries"]["records"].insert(0, other)
    campaign.persist()
    gold.publish("test")
    expected = min(campaign.ids["exercise_entries"], UUID(other["page_id"]))
    assert campaign.read("SELECT winning_entry_id FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(expected,)]

def test_new_invalid_entry_is_retained_flagged_and_excluded(campaign):
    """N3: a new invalid entry has no accepted version and cannot contribute to Gold."""
    valid = deepcopy(campaign.entry)
    valid["page_id"] = str(uuid4())
    campaign.set_pair(-1, 8)
    campaign.extraction["sources"]["exercise_entries"]["records"].append(valid)
    run_id = campaign.persist()
    gold.publish("test")
    entry_id = campaign.ids["exercise_entries"]
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (run_id, entry_id), role="runtime") == [(campaign.entry,)]
    assert ("invalid_measurement",) in campaign.read(
        "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
        (run_id, entry_id), role="runtime")
    assert campaign.read("SELECT count(*) FROM silver.measurement_versions WHERE entry_id = %s",
                         (entry_id,), role="runtime") == [(0,)]
    assert campaign.read("SELECT winning_entry_id FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(UUID(valid["page_id"]),)]
    assert campaign.read("SELECT eligible_entry_count FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(1,)]


def test_relationship_only_correction_and_repeated_invalid_observations(campaign):
    """A valid relationship correction preserves measurements; repeated invalid edits add no versions."""
    second = deepcopy(campaign.extraction["sources"]["workout_log"]["records"][0])
    second["page_id"] = str(uuid4())
    campaign.extraction["sources"]["workout_log"]["records"].append(second)
    campaign.persist()
    gold.publish("test")
    entry_id = campaign.ids["exercise_entries"]
    initial_versions = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s "
                                     "ORDER BY version_number", (entry_id,), role="runtime")
    campaign.entry["properties"]["workout_log"]["value"] = [{"id": second["page_id"]}]
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT workout_session_id, weight_kg, reps FROM gold.exercise_progression "
                         "WHERE winning_entry_id = %s", (entry_id,)) == [
                             (UUID(second["page_id"]), Decimal("60"), Decimal("8"))]
    campaign.set_pair(-1, 8)
    for _ in range(2):
        run_id = campaign.persist()
        assert ("invalid_measurement",) in campaign.read(
            "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s",
            (run_id, entry_id), role="runtime")
        gold.publish("test")
        assert campaign.read("SELECT workout_session_id, weight_kg, reps FROM gold.exercise_progression "
                             "WHERE winning_entry_id = %s", (entry_id,)) == [
                                 (UUID(second["page_id"]), Decimal("60"), Decimal("8"))]
        assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s "
                             "ORDER BY version_number", (entry_id,), role="runtime") == initial_versions

def test_same_source_reingestion_preserves_measurement_and_reporting_rows(campaign):
    """R1: actual Bronze, Silver and Gold reruns keep one result and one version."""
    campaign.persist()
    gold.publish("test")
    previous = campaign.snapshot()
    versions = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s "
                             "ORDER BY version_number", (campaign.ids["exercise_entries"],), role="runtime")
    assert len(versions) == 1
    assert campaign.read("SELECT weight_kg, reps FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(Decimal("60"), Decimal("8"))]
    campaign.persist()
    gold.publish("test")
    current = campaign.snapshot()
    for table in ("exercise_progression", "workout_duration", "daily_exercise_progression"):
        assert current[table] == previous[table]
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                         (campaign.ids["exercise_entries"],), role="runtime") == versions

def test_available_empty_session_has_insufficient_duration_and_no_progression(campaign):
    """An available session still has a duration row when it has no entries."""
    campaign.extraction["sources"]["exercise_entries"]["records"] = []
    campaign.persist()
    gold.publish("test")
    session = campaign.ids["workout_log"]
    assert campaign.read("SELECT eligible_entry_count, timestamped_entry_count, duration_status, "
                         "duration_seconds FROM gold.workout_duration WHERE workout_session_id = %s",
                         (session,)) == [(0, 0, "INSUFFICIENT_DATA", None)]
    assert campaign.read("SELECT workout_session_id FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (session,)) == []


@pytest.mark.parametrize("unavailability", ["archived", "missing"])
def test_unavailable_session_removes_current_reports_but_preserves_history(campaign, unavailability):
    """Archived and absent sessions cannot report, while accepted measurements survive."""
    campaign.persist()
    gold.publish("test")
    entry, session = campaign.ids["exercise_entries"], campaign.ids["workout_log"]
    before = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                           (entry,), role="runtime")
    assert len(before) == 1
    sessions = campaign.extraction["sources"]["workout_log"]["records"]
    if unavailability == "archived":
        sessions[0]["archived"] = True
    else:
        sessions.clear()
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT workout_session_id FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (session,)) == []
    assert campaign.read("SELECT workout_session_id FROM gold.workout_duration WHERE workout_session_id = %s",
                         (session,)) == []
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id = %s ORDER BY version_number",
                         (entry,), role="runtime") == before


def test_unavailable_exercise_excludes_its_entry_but_preserves_other_entry(campaign):
    """Only the entry linked to an unavailable exercise stops contributing."""
    other_exercise = deepcopy(campaign.extraction["sources"]["exercise"]["records"][0])
    other_exercise["page_id"] = str(uuid4())
    other_entry = deepcopy(campaign.entry)
    other_entry["page_id"] = str(uuid4())
    other_entry["properties"]["exercise"]["value"] = [{"id": other_exercise["page_id"]}]
    other_entry["properties"]["set_1_weight"]["value"] = 50
    campaign.extraction["sources"]["exercise"]["records"].append(other_exercise)
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other_entry)
    campaign.persist()
    gold.publish("test")
    entry_ids = (campaign.ids["exercise_entries"], UUID(other_entry["page_id"]))
    before = campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) "
                           "ORDER BY entry_id, version_number", entry_ids, role="runtime")
    assert len(before) == 2
    campaign.extraction["sources"]["exercise"]["records"][0]["archived"] = True
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT reporting_eligible FROM silver.exercise_entries WHERE page_id = %s",
                         (entry_ids[0],), role="runtime") == [(False,)]
    assert campaign.read("SELECT exercise_id, weight_kg, reps FROM gold.exercise_progression "
                         "WHERE workout_session_id = %s", (campaign.ids["workout_log"],)) == [
                             (UUID(other_exercise["page_id"]), Decimal("50"), Decimal("8"))]
    assert campaign.read("SELECT eligible_entry_count, timestamped_entry_count, duration_status, duration_seconds "
                         "FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(1, 1, "INSUFFICIENT_DATA", None)]
    assert campaign.read("SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) "
                         "ORDER BY entry_id, version_number", entry_ids, role="runtime") == before


def test_new_exercise_is_reported_after_subsequent_extraction(campaign):
    """New synthetic exercise identities need no code or configuration changes."""
    campaign.persist()
    gold.publish("test")
    session = campaign.ids["workout_log"]
    assert campaign.read("SELECT exercise_id, weight_kg, reps FROM gold.exercise_progression "
                         "WHERE workout_session_id = %s", (session,)) == [
                             (campaign.ids["exercise"], Decimal("60"), Decimal("8"))]
    new_exercise = deepcopy(campaign.extraction["sources"]["exercise"]["records"][0])
    new_exercise["page_id"] = str(uuid4())
    new_entry = deepcopy(campaign.entry)
    new_entry["page_id"] = str(uuid4())
    new_entry["properties"]["exercise"]["value"] = [{"id": new_exercise["page_id"]}]
    new_entry["properties"]["set_1_weight"]["value"] = 75
    new_entry["properties"]["set_1_reps"]["value"] = 5
    campaign.extraction["sources"]["exercise"]["records"].append(new_exercise)
    campaign.extraction["sources"]["exercise_entries"]["records"].append(new_entry)
    campaign.persist()
    gold.publish("test")
    assert set(campaign.read("SELECT exercise_id, weight_kg, reps FROM gold.exercise_progression "
                             "WHERE workout_session_id = %s", (session,))) == {
                                 (campaign.ids["exercise"], Decimal("60"), Decimal("8")),
                                 (UUID(new_exercise["page_id"]), Decimal("75"), Decimal("5"))}


def test_identical_daily_results_choose_lowest_session_uuid(campaign):
    """Equal session results retain both rows and deterministically pick the lower UUID."""
    sessions = campaign.extraction["sources"]["workout_log"]["records"]
    first = sessions[0]
    first["properties"]["created_time"]["value"] = "2026-01-09T02:00:00Z"
    second = deepcopy(first)
    second["page_id"] = str(uuid4())
    second_entry = deepcopy(campaign.entry)
    second_entry["page_id"] = str(uuid4())
    second_entry["properties"]["workout_log"]["value"] = [{"id": second["page_id"]}]
    sessions.append(second)
    campaign.extraction["sources"]["exercise_entries"]["records"].append(second_entry)
    campaign.persist()
    gold.publish("test")
    session_ids = {campaign.ids["workout_log"], UUID(second["page_id"])}
    rows = campaign.read("SELECT workout_session_id, weight_kg, reps FROM gold.exercise_progression "
                         "WHERE exercise_id = %s", (campaign.ids["exercise"],))
    assert set(rows) == {(session, Decimal("60"), Decimal("8")) for session in session_ids}
    daily_query = "SELECT workout_session_id, weight_kg, reps FROM gold.daily_exercise_progression WHERE exercise_id = %s"
    expected = [(min(session_ids), Decimal("60"), Decimal("8"))]
    assert campaign.read(daily_query, (campaign.ids["exercise"],)) == expected
    before = campaign.snapshot()
    assert gold.publish("test") is False
    assert campaign.snapshot() == before
    assert campaign.read(daily_query, (campaign.ids["exercise"],)) == expected


@pytest.mark.parametrize("corruption", ["weight", "lineage", "duration", "copied_name"])
def test_count_preserving_corruption_is_rejected_and_exact_rows_restored(campaign, corruption):
    """A same-source no-op rejects changed content without silently repairing it."""
    # The second entry has the same accepted pair, so the altered lineage can
    # still point to a real version even though it is not the deterministic winner.
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-02T00:00:00Z"
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    other["properties"]["created_time"]["value"] = "2026-01-02T00:05:00Z"
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    campaign.persist()
    assert gold.publish("test") is True
    original_snapshot = campaign.snapshot()
    if corruption in ("weight", "lineage"):
        table = "gold.exercise_progression"
        columns = ("workout_session_id", "exercise_id", "session_name", "exercise_name",
                   "session_created_at", "reporting_date", "week_start", "weight_kg", "reps",
                   "winning_entry_id", "winning_set_number", "measurement_version", "measurement_run_id")
        predicate = "workout_session_id = %s AND exercise_id = %s"
        keys = (campaign.ids["workout_log"], campaign.ids["exercise"])
    else:
        table = "gold.workout_duration"
        columns = ("workout_session_id", "session_name", "session_created_at", "reporting_date", "week_start",
                   "eligible_entry_count", "timestamped_entry_count", "earliest_entry_at", "latest_entry_at",
                   "duration_seconds", "duration_status")
        predicate = "workout_session_id = %s"
        keys = (campaign.ids["workout_log"],)
    column_list = ", ".join(columns)
    insert = "INSERT INTO " + table + " (" + column_list + ") VALUES (" + ", ".join(["%s"] * len(columns)) + ")"
    delete = "DELETE FROM " + table + " WHERE " + predicate + " RETURNING " + column_list
    connection = verified_connection("gold")
    committed_corruption = False
    original = None
    changed = None
    try:
        removed = connection.execute(delete, keys).fetchall()
        assert len(removed) == 1
        original = removed[0]
        values = list(original)
        if corruption == "weight":
            values[columns.index("weight_kg")] += Decimal("1")
        elif corruption == "lineage":
            # Both entries have version 1 in the same run with the same pair.
            entry_ids = {campaign.ids["exercise_entries"], UUID(other["page_id"])}
            entry_ids.remove(original[columns.index("winning_entry_id")])
            values[columns.index("winning_entry_id")] = entry_ids.pop()
        elif corruption == "duration":
            assert original[columns.index("duration_seconds")] == Decimal("300")
            values[columns.index("latest_entry_at")] += timedelta(seconds=60)
            values[columns.index("duration_seconds")] += Decimal("60")
        else:
            values[columns.index("session_name")] = "Altered fictional session"
        changed = tuple(values)
        connection.execute(insert, changed)
        connection.commit()
        committed_corruption = True
        corrupted_snapshot = campaign.snapshot()
        assert corrupted_snapshot != original_snapshot
        for table_name in ("exercise_progression", "workout_duration", "publication_state"):
            assert len(corrupted_snapshot[table_name]) == len(original_snapshot[table_name])
        assert corrupted_snapshot["publication_state"] == original_snapshot["publication_state"]
        with pytest.raises(gold.GoldPublicationError):
            gold.publish("test")
        assert campaign.snapshot() == corrupted_snapshot
    finally:
        try:
            if committed_corruption:
                # Roll back rather than replace anything if the guarded row is
                # no longer the exact synthetic corruption this case inserted.
                removed = connection.execute(delete, keys).fetchall()
                assert removed == [changed]
                connection.execute(insert, original)
                connection.commit()
            else:
                connection.rollback()
        finally:
            connection.close()
    assert campaign.snapshot() == original_snapshot
    assert gold.publish("test") is False
    assert campaign.snapshot() == original_snapshot


def test_issue24_final_progression_sessions_and_exercises(campaign):
    """E1-E4 preserve four distinct session/exercise pairs and winning sets."""
    sessions = campaign.extraction["sources"]["workout_log"]["records"]
    exercises = campaign.extraction["sources"]["exercise"]["records"]
    entries = campaign.extraction["sources"]["exercise_entries"]["records"]
    for number in range(2):
        session = deepcopy(sessions[0])
        session["page_id"] = str(uuid4())
        sessions.append(session)
    exercise = deepcopy(exercises[0])
    exercise["page_id"] = str(uuid4())
    exercises.append(exercise)
    labels = [(session, "session_name", f"Push Day {index:02}")
              for index, session in enumerate(sessions, 1)]
    labels.extend([(exercises[0], "exercise_name", "Bench press"),
                   (exercises[1], "exercise_name", "Shoulder press")])
    for record, field, name in labels:
        record["properties"][field]["value"] = [{"type": "text", "text": {"content": name},
                                                   "plain_text": name}]

    # The expected identities are defined independently of the query and its ordering.
    fixtures = [
        (sessions[0], exercises[0], (60, 10), (65, 6), (65, 6, 2)),
        (sessions[0], exercises[1], (30, 8), (27.5, 12), (30, 8, 1)),
        (sessions[1], exercises[0], (62.5, 8), (60, 10), (62.5, 8, 1)),
        (sessions[2], exercises[0], (65, 10), (67.5, 5), (67.5, 5, 2)),
    ]
    template = deepcopy(campaign.entry)
    entries.clear()
    expected = set()
    for session, exercise, first, second, winner in fixtures:
        entry = deepcopy(template)
        entry["page_id"] = str(uuid4())
        props = entry["properties"]
        props["workout_log"]["value"] = [{"id": session["page_id"]}]
        props["exercise"]["value"] = [{"id": exercise["page_id"]}]
        for number, pair in enumerate((first, second), 1):
            props[f"set_{number}_weight"]["value"], props[f"set_{number}_reps"]["value"] = pair
        entries.append(entry)
        expected.add((UUID(session["page_id"]), UUID(exercise["page_id"]),
                      Decimal(str(winner[0])), Decimal(str(winner[1])), UUID(entry["page_id"]), winner[2]))
    campaign.persist()
    gold.publish("test")
    rows = campaign.read("SELECT workout_session_id, exercise_id, weight_kg, reps, winning_entry_id, "
                         "winning_set_number FROM gold.exercise_progression WHERE workout_session_id = ANY(%s)",
                         ([UUID(session["page_id"]) for session in sessions],))
    assert len(rows) == 4
    assert set(rows) == expected


def test_issue24_final_winning_entry_and_set(campaign):
    """E7 identifies Entry B and its first set when entries compete."""
    session = campaign.extraction["sources"]["workout_log"]["records"][0]
    exercise = campaign.extraction["sources"]["exercise"]["records"][0]
    for record, field, name in [(session, "session_name", "Pull Day 01"),
                                (exercise, "exercise_name", "Row machine")]:
        record["properties"][field]["value"] = [{"type": "text", "text": {"content": name},
                                                   "plain_text": name}]
    campaign.set_pair(40, 8)
    campaign.set_pair(37.5, 12, 2)
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    other["properties"]["set_1_reps"]["value"] = 10
    other["properties"]["set_2_weight"]["value"] = 35
    other["properties"]["set_2_reps"]["value"] = 15
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT exercise_id, weight_kg, reps, winning_entry_id, winning_set_number "
                         "FROM gold.exercise_progression WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [
                             (campaign.ids["exercise"], Decimal("40"), Decimal("10"), UUID(other["page_id"]), 1)]


@pytest.mark.parametrize("start,end,status,duration", [
    (datetime(2026, 1, 5, 23, 50, tzinfo=timezone(timedelta(hours=8))),
     datetime(2026, 1, 6, 0, 20, tzinfo=timezone(timedelta(hours=8))), "VALID", Decimal("1800")),
    (datetime(2026, 1, 5, 8, 0, tzinfo=timezone(timedelta(hours=8))),
     datetime(2026, 1, 5, 18, 0, tzinfo=timezone(timedelta(hours=8))), "VALID", Decimal("36000")),
    (datetime(2026, 1, 5, 8, 0, tzinfo=timezone(timedelta(hours=8))),
     datetime(2026, 1, 5, 18, 0, 1, tzinfo=timezone(timedelta(hours=8))), "INVALID", None),
], ids=["D6-local-midnight", "D7-ten-hours", "D8-over-ten-hours"])
def test_issue24_final_local_duration_boundaries(campaign, start, end, status, duration):
    """D6-D8 check exact Manila local times, entry counts and saved durations."""
    # Manila is UTC+08:00 on these dates; the offset avoids a platform tzdata dependency.
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    campaign.entry["properties"]["created_time"]["value"] = start.isoformat()
    other["properties"]["created_time"]["value"] = end.isoformat()
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT eligible_entry_count, timestamped_entry_count, earliest_entry_at, latest_entry_at, "
                         "duration_status, duration_seconds FROM gold.workout_duration WHERE workout_session_id = %s",
                         (campaign.ids["workout_log"],)) == [(2, 2, start, end, status, duration)]


@pytest.mark.parametrize("link_kind,reason", [
    ("missing", "workout_relation_missing"),
    ("unresolved", "workout_relation_unresolved"),
], ids=["N5-missing", "N6-unresolved"])
def test_issue24_final_link_recovery(campaign, link_kind, reason):
    """N5/N6 retain invalid observations and recover them without duplicate versions."""
    valid = deepcopy(campaign.entry)
    valid["page_id"] = str(uuid4())
    campaign.set_pair(65, 8)
    campaign.set_pair(None, None, 2)
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-05T00:10:00Z"
    valid["properties"]["created_time"]["value"] = "2026-01-05T00:00:00Z"
    missing_session = uuid4()
    target = [] if link_kind == "missing" else [{"id": str(missing_session)}]
    campaign.entry["properties"]["workout_log"]["value"] = target
    campaign.extraction["sources"]["exercise_entries"]["records"].append(valid)
    entry_id = campaign.ids["exercise_entries"]
    session_id = campaign.ids["workout_log"]
    exercise_id = campaign.ids["exercise"]
    initial_entry = deepcopy(campaign.entry)
    initial_run = campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (initial_run, entry_id), role="runtime") == [(initial_entry,)]
    issue_query = "SELECT reason FROM silver.validation_issues WHERE run_id = %s AND page_id = %s"
    assert (reason,) in campaign.read(issue_query, (initial_run, entry_id), role="runtime")
    assert campaign.read("SELECT reporting_eligible FROM silver.exercise_entries WHERE page_id = %s",
                         (entry_id,), role="runtime") == [(False,)]
    progression = ("SELECT workout_session_id, exercise_id, weight_kg, reps, winning_entry_id, winning_set_number "
                   "FROM gold.exercise_progression WHERE workout_session_id = %s")
    assert campaign.read(progression, (session_id,)) == [
        (session_id, exercise_id, Decimal("60"), Decimal("8"), UUID(valid["page_id"]), 1)]
    assert campaign.read("SELECT count(*) FROM gold.exercise_progression WHERE winning_entry_id = %s",
                         (entry_id,)) == [(0,)]
    duration_query = ("SELECT eligible_entry_count, timestamped_entry_count, duration_status, duration_seconds "
                      "FROM gold.workout_duration WHERE workout_session_id = %s")
    assert campaign.read(duration_query, (session_id,)) == [(1, 1, "INSUFFICIENT_DATA", None)]

    if link_kind == "missing":
        campaign.entry["properties"]["workout_log"]["value"] = [{"id": str(session_id)}]
        recovered_session = session_id
    else:
        # Resolve the original target by introducing that exact page, not by changing the entry.
        session = deepcopy(campaign.extraction["sources"]["workout_log"]["records"][0])
        session["page_id"] = str(missing_session)
        campaign.extraction["sources"]["workout_log"]["records"].append(session)
        assert campaign.entry == initial_entry
        recovered_session = missing_session
    assert campaign.entry["page_id"] == initial_entry["page_id"]
    for field in ("set_1_weight", "set_1_reps", "set_2_weight", "set_2_reps"):
        assert campaign.entry["properties"][field] == initial_entry["properties"][field]
    corrected_run = campaign.persist()
    gold.publish("test")
    assert campaign.read("SELECT reporting_eligible FROM silver.exercise_entries WHERE page_id = %s",
                         (entry_id,), role="runtime") == [(True,)]
    assert campaign.read(progression, (recovered_session,)) == [
        (recovered_session, exercise_id, Decimal("65"), Decimal("8"), entry_id, 1)]
    if link_kind == "missing":
        assert campaign.read(duration_query, (session_id,)) == [(2, 2, "VALID", Decimal("600"))]
    else:
        assert campaign.read(duration_query, (recovered_session,)) == [(1, 1, "INSUFFICIENT_DATA", None)]
        assert campaign.read(progression, (session_id,)) == [
            (session_id, exercise_id, Decimal("60"), Decimal("8"), UUID(valid["page_id"]), 1)]
        assert campaign.read(duration_query, (session_id,)) == [(1, 1, "INSUFFICIENT_DATA", None)]
    assert campaign.read("SELECT payload FROM bronze.source_records WHERE run_id = %s AND page_id = %s",
                         (initial_run, entry_id), role="runtime") == [(initial_entry,)]
    assert (reason,) in campaign.read(issue_query, (initial_run, entry_id), role="runtime")
    assert (reason,) not in campaign.read(issue_query, (corrected_run, entry_id), role="runtime")
    assert campaign.read("SELECT workout_status FROM silver.relationship_history WHERE run_id = %s AND entry_id = %s",
                         (initial_run, entry_id), role="runtime") == [(link_kind,)]
    version_query = "SELECT * FROM silver.measurement_versions WHERE entry_id IN (%s, %s) ORDER BY entry_id, version_number"
    ids = (entry_id, UUID(valid["page_id"]))
    versions = campaign.read(version_query, ids, role="runtime")
    assert len(versions) == 2
    expected_progression = campaign.read(progression, (recovered_session,))
    campaign.persist()
    gold.publish("test")
    assert campaign.read(version_query, ids, role="runtime") == versions
    assert campaign.read(progression, (recovered_session,)) == expected_progression


def test_corrupted_processed_bronze_history_blocks_publication(campaign):
    """G22: an inventoried appended observation violates the committed manifest.

    This destructive synthetic integrity case runs last because the deliberately
    corrupted fixture remains committed for the owner's guarded cleanup.
    """
    extra_page = str(uuid4())
    run_id = campaign.persist(extra_inventory={"exercise": [extra_page]})
    gold.publish("test")
    before = campaign.snapshot()
    connection = verified_connection()
    try:
        connection.execute("INSERT INTO bronze.source_records "
            "(run_id, page_id, source_name, database_id, data_source_id, source_created_at, "
            "source_last_edited_at, payload) "
            "SELECT run_id, %s, source_name, database_id, data_source_id, source_created_at, "
            "source_last_edited_at, jsonb_set(payload, '{page_id}', to_jsonb(%s::text)) "
            "FROM bronze.source_records WHERE run_id = %s AND source_name = 'exercise'",
            (extra_page, extra_page, run_id))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("test")
    assert campaign.snapshot() == before
