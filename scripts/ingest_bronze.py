"""Validate a complete Notion extraction and atomically persist Bronze observations.

Importing this module does not access configuration, Notion, or PostgreSQL.
"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from uuid import UUID, uuid4

import psycopg

from scripts import extract_notion_workouts as extractor
from scripts import verify_notion_schema as schema
from scripts.database import DatabaseConnectionError, connect_database


SOURCE_NAMES = ("exercise_entries", "workout_log", "exercise")
MAX_ATTEMPTS = 3
TRANSIENT_STATES = {"40001", "40P01", "55P03"}


class LoaderError(RuntimeError):
    """A safe loader failure whose message contains no private values."""


class PreparationError(LoaderError):
    """An extraction or prepared run failed validation."""


class PersistenceError(LoaderError):
    """Persistence failed or an existing run conflicts with this extraction."""


class UncertainCommitError(PersistenceError):
    """The database could not establish the outcome of a commit."""


@dataclass(frozen=True)
class Observation:
    """Typed lineage and the complete serialized record for one source page."""

    page_id: UUID
    source_name: str
    database_id: UUID
    data_source_id: UUID
    source_created_at: datetime
    source_last_edited_at: datetime
    payload_json: str


@dataclass(frozen=True)
class PreparedRun:
    """A stable logical run retained in memory throughout persistence retries."""

    run_id: UUID
    started_at: datetime
    completed_at: datetime
    manifest_json: str
    observations: tuple[Observation, ...]


def _uuid(value):
    """Return a parsed UUID or raise a safe preparation failure."""
    try:
        if not isinstance(value, str) or not value.strip():
            raise ValueError
        return UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise PreparationError("An identifier is missing or malformed.") from None


def _timestamp(value):
    """Return an aware timestamp from extracted text, rejecting invalid values."""
    try:
        if not isinstance(value, str):
            raise ValueError
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result
    except (ValueError, TypeError, OverflowError):
        raise PreparationError("A source timestamp is missing or malformed.") from None


def _aware(value):
    """Require a timezone-aware datetime for run and typed source metadata."""
    try:
        return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    except (ValueError, OverflowError):
        return False


def _json_value(value):
    """Reject non-JSON values and strings PostgreSQL JSONB cannot represent."""
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PreparationError("An extracted record is not JSON-compatible.")
        return
    if isinstance(value, str):
        try:
            if "\x00" in value:
                raise ValueError
            value.encode("utf-8")
            return
        except (UnicodeError, ValueError):
            raise PreparationError("An extracted record is not JSON-compatible.") from None
    if isinstance(value, list):
        for item in value:
            _json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PreparationError("An extracted record is not JSON-compatible.")
            _json_value(key)
            _json_value(item)
        return
    raise PreparationError("An extracted record is not JSON-compatible.")


def _serialize(value):
    """Serialize a JSON-compatible value without mutating or losing its contents."""
    try:
        _json_value(value)
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise PreparationError("An extracted record is not JSON-compatible.") from None


def _record_fields(record, source_id):
    """Derive page identity and timestamps while checking parent lineage."""
    if not isinstance(record, dict) or not isinstance(record.get("properties"), dict):
        raise PreparationError("An extracted record is malformed.")
    parent = record.get("parent")
    if not isinstance(parent, dict) or parent.get("type") != "data_source_id":
        raise PreparationError("An extracted record has invalid parent lineage.")
    if _uuid(parent.get("data_source_id")) != source_id:
        raise PreparationError("An extracted record has invalid parent lineage.")
    for flag in ("archived", "is_archived", "in_trash"):
        if flag in record and not isinstance(record[flag], bool):
            raise PreparationError("An extracted record has a malformed flag.")
    return (_uuid(record.get("page_id")), _timestamp(record.get("created_time")),
            _timestamp(record.get("last_edited_time")))


def _validate_properties(record, source_name, source_config=None):
    """Require complete, typed mapped properties without exposing their IDs or values."""
    properties = record["properties"]
    expected_fields = schema.EXPECTED_FIELDS[source_name]
    if set(properties) != set(expected_fields):
        raise PreparationError("An extracted record has invalid mapped properties.")
    seen_ids = set()
    for field, expected_type in expected_fields.items():
        prop = properties[field]
        if not isinstance(prop, dict):
            raise PreparationError("An extracted record has invalid mapped properties.")
        property_id = prop.get("id")
        if (not isinstance(property_id, str) or not property_id.strip() or property_id in seen_ids
                or prop.get("type") != expected_type or "value" not in prop
                or (source_config is not None and property_id != source_config["properties"][field]["id"])):
            raise PreparationError("An extracted record has invalid mapped properties.")
        seen_ids.add(property_id)
        extractor.check_value(prop["value"], expected_type)


def prepare_extraction(configuration, extraction, run_id, started_at, completed_at):
    """Validate configuration and an entire extraction without I/O or input mutation.

    Derive every typed field from its source envelope and record. Return a stable
    prepared run; reject inconsistent lineage, duplicate pages, and malformed data
    with a safe PreparationError before any database connection is opened.
    """
    try:
        if schema.check_configuration(configuration):
            raise PreparationError("Configuration preflight failed.")
        if not isinstance(run_id, UUID) or not _aware(started_at) or not _aware(completed_at) or completed_at < started_at:
            raise PreparationError("Run identity or extraction times are malformed.")
        if not isinstance(extraction, dict) or set(extraction) != {"sources"}:
            raise PreparationError("Extraction sources are malformed.")
        sources = extraction["sources"]
        if not isinstance(sources, dict) or set(sources) != set(SOURCE_NAMES):
            raise PreparationError("Extraction sources are missing or unexpected.")
        manifest = {}
        observations = []
        seen = set()
        for name in SOURCE_NAMES:
            source = sources[name]
            config = configuration["sources"][name]
            if not isinstance(source, dict) or not isinstance(source.get("records"), list):
                raise PreparationError("An extraction source is malformed.")
            database_id = _uuid(source.get("database_id"))
            data_source_id = _uuid(source.get("data_source_id"))
            if database_id != _uuid(config["database_id"]) or data_source_id != _uuid(config["data_source_id"]):
                raise PreparationError("An extraction source identity does not match configuration.")
            manifest[name] = {"database_id": str(database_id), "data_source_id": str(data_source_id),
                              "record_count": len(source["records"])}
            for record in source["records"]:
                page_id, created, edited = _record_fields(record, data_source_id)
                if page_id in seen:
                    raise PreparationError("An extraction contains duplicate page identities.")
                seen.add(page_id)
                _validate_properties(record, name, config)
                observations.append(Observation(page_id, name, database_id, data_source_id,
                                                created, edited, _serialize(record)))
        prepared = PreparedRun(run_id, started_at, completed_at, _serialize(manifest), tuple(observations))
        _validate_prepared(prepared)
        return prepared
    except PreparationError:
        raise
    except Exception:
        raise PreparationError("Extraction could not be prepared safely.") from None


def _validate_prepared(prepared):
    """Recheck typed metadata against preserved payloads before opening a database.

    This detects accidental corruption between preparation and persistence. The
    JSON strings themselves are retained for PostgreSQL's JSONB comparison.
    """
    try:
        if (not isinstance(prepared, PreparedRun) or not isinstance(prepared.run_id, UUID)
                or not _aware(prepared.started_at) or not _aware(prepared.completed_at)
                or prepared.completed_at < prepared.started_at or not isinstance(prepared.observations, tuple)):
            raise PreparationError("Prepared run is malformed.")
        manifest = schema.decode_json(prepared.manifest_json)
        if not isinstance(manifest, dict) or set(manifest) != set(SOURCE_NAMES):
            raise PreparationError("Prepared source manifest is malformed.")
        counts = {name: 0 for name in SOURCE_NAMES}
        seen = set()
        data_sources = set()
        for name in SOURCE_NAMES:
            entry = manifest[name]
            if (not isinstance(entry, dict) or set(entry) != {"database_id", "data_source_id", "record_count"}
                    or type(entry["record_count"]) is not int or entry["record_count"] < 0):
                raise PreparationError("Prepared source manifest is malformed.")
            _uuid(entry["database_id"])
            data_source_id = _uuid(entry["data_source_id"])
            if data_source_id in data_sources:
                raise PreparationError("Prepared source identities are not distinct.")
            data_sources.add(data_source_id)
        for observation in prepared.observations:
            if not isinstance(observation, Observation) or observation.source_name not in counts:
                raise PreparationError("Prepared source metadata is malformed.")
            entry = manifest[observation.source_name]
            if (not isinstance(observation.page_id, UUID) or not isinstance(observation.database_id, UUID)
                    or not isinstance(observation.data_source_id, UUID)
                    or observation.database_id != _uuid(entry["database_id"])
                    or observation.data_source_id != _uuid(entry["data_source_id"])
                    or not _aware(observation.source_created_at) or not _aware(observation.source_last_edited_at)):
                raise PreparationError("Prepared source metadata is inconsistent.")
            payload = schema.decode_json(observation.payload_json)
            _json_value(payload)
            page, created, edited = _record_fields(payload, observation.data_source_id)
            _validate_properties(payload, observation.source_name)
            if (page != observation.page_id or created != observation.source_created_at
                    or edited != observation.source_last_edited_at or page in seen):
                raise PreparationError("Prepared page identity or timestamps are inconsistent.")
            seen.add(page)
            counts[observation.source_name] += 1
        if any(counts[name] != manifest[name]["record_count"] for name in SOURCE_NAMES):
            raise PreparationError("Prepared source counts are inconsistent.")
    except PreparationError:
        raise
    except Exception:
        raise PreparationError("Prepared run is malformed.") from None


def _close(connection):
    """Discard a connection while suppressing potentially sensitive cleanup errors."""
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass


def _limits(connection):
    """Use fresh statement snapshots and bound waits for competing attempts."""
    # ON CONFLICT can wait for an initially invisible row; READ COMMITTED lets
    # the following SELECT see the winning transaction after it commits.
    connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
    connection.execute("SET LOCAL lock_timeout = '5s'")
    connection.execute("SET LOCAL statement_timeout = '30s'")


def _compare_run(connection, prepared):
    """Return absent, identical, or conflicting using PostgreSQL JSONB equality.

    One statement gives the run, count, and every observation a single MVCC
    snapshot. This prevents concurrent inserts from slipping between checks.
    """
    expected = [{
        "page_id": str(item.page_id), "source_name": item.source_name,
        "database_id": str(item.database_id), "data_source_id": str(item.data_source_id),
        "source_created_at": item.source_created_at.isoformat(),
        "source_last_edited_at": item.source_last_edited_at.isoformat(),
        # Keep the original JSON text intact until PostgreSQL parses it as JSONB.
        "payload_text": item.payload_json,
    } for item in prepared.observations]
    expected_json = json.dumps(expected, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    row = connection.execute(
        "WITH expected AS (SELECT * FROM jsonb_to_recordset(%s::jsonb) AS e("
        "page_id uuid, source_name text, database_id uuid, data_source_id uuid, "
        "source_created_at timestamptz, source_last_edited_at timestamptz, payload_text text)), "
        "candidate AS (SELECT * FROM bronze.ingestion_runs WHERE run_id = %s) "
        "SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM candidate) THEN 'absent' "
        "WHEN EXISTS (SELECT 1 FROM candidate WHERE started_at = %s "
        "AND extraction_completed_at = %s AND source_manifest IS NOT NULL "
        "AND source_manifest = %s::jsonb) "
        "AND (SELECT count(*) FROM bronze.source_records WHERE run_id = %s) = %s "
        "AND NOT EXISTS (SELECT 1 FROM expected e LEFT JOIN bronze.source_records r "
        "ON r.run_id = %s AND r.page_id = e.page_id WHERE r.page_id IS NULL OR "
        "(r.source_name, r.database_id, r.data_source_id, r.source_created_at, "
        "r.source_last_edited_at, r.payload) IS DISTINCT FROM "
        "(e.source_name, e.database_id, e.data_source_id, e.source_created_at, "
        "e.source_last_edited_at, e.payload_text::jsonb)) "
        "THEN 'identical' ELSE 'conflict' END",
        (expected_json, prepared.run_id, prepared.started_at, prepared.completed_at,
         prepared.manifest_json, prepared.run_id, len(expected), prepared.run_id),
    ).fetchone()
    if row not in (("absent",), ("identical",), ("conflict",)):
        raise PersistenceError("Run verification failed.")
    return row[0]


def _claim_or_compare(connection, prepared):
    """Claim the unique key or classify an already committed run."""
    _limits(connection)
    claimed = connection.execute(
        "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at, source_manifest) "
        "VALUES (%s, %s, %s, %s::jsonb) ON CONFLICT (run_id) DO NOTHING RETURNING run_id",
        (prepared.run_id, prepared.started_at, prepared.completed_at, prepared.manifest_json),
    ).fetchone()
    if claimed is None:
        return _compare_run(connection, prepared)
    return "claimed"


def _insert_observations(connection, prepared):
    """Insert all observations in the transaction that claimed the run key."""
    for item in prepared.observations:
        connection.execute(
            "INSERT INTO bronze.source_records (run_id, page_id, source_name, database_id, "
            "data_source_id, source_created_at, source_last_edited_at, payload) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
            (prepared.run_id, item.page_id, item.source_name, item.database_id, item.data_source_id,
             item.source_created_at, item.source_last_edited_at, item.payload_json),
        )


def _transient(error, connection):
    """Classify only known transient states or an actually interrupted connection."""
    state = getattr(error, "sqlstate", None)
    if isinstance(state, str):
        return state in TRANSIENT_STATES or state in {"08003", "08006", "08007"}
    # OperationalError can also mean a permanent local failure, so require
    # Psycopg's explicit interrupted-connection indicator when no state exists.
    return (state is None and isinstance(error, psycopg.OperationalError)
            and connection is not None and getattr(connection, "broken", False) is True)


def _verify_uncertain(environment, prepared):
    """Inspect an uncertain commit using a fresh verified connection, or fail closed."""
    connection = None
    try:
        connection = connect_database(environment)
        _limits(connection)
        return _compare_run(connection, prepared)
    except Exception:
        raise UncertainCommitError("Commit outcome could not be verified.") from None
    finally:
        _close(connection)


def persist_run(environment, prepared):
    """Atomically persist or verify a prepared run with at most three attempts.

    Return (is_replay, attempt_count). A lost commit confirmation is checked on
    a fresh connection before another unique-key-guarded attempt. No extraction
    occurs here; failures expose no database errors or private values.
    """
    if environment not in ("dev", "test"):
        raise PreparationError("Choose an explicit supported database environment.")
    _validate_prepared(prepared)
    unresolved = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        connection = None
        try:
            connection = connect_database(environment)
            outcome = _claim_or_compare(connection, prepared)
            if outcome in ("claimed", "identical", "conflict"):
                # A claimed key proves the earlier transaction resolved; a visible
                # row establishes its committed contents.
                unresolved = False
            if outcome == "conflict":
                raise PersistenceError("Existing run conflicts with the prepared extraction.")
            if outcome == "absent":
                raise PersistenceError("Existing run could not be verified.")
            if outcome == "identical":
                connection.rollback()
                return True, attempt
            _insert_observations(connection, prepared)
            try:
                connection.commit()
            except Exception as commit_error:
                state = getattr(commit_error, "sqlstate", None)
                if state in TRANSIENT_STATES:
                    # PostgreSQL reported a transaction-aborting error: this is a
                    # confirmed rollback, rather than a lost commit confirmation.
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                    _close(connection)
                    connection = None
                    if attempt < MAX_ATTEMPTS:
                        time.sleep(0.1 * attempt)
                        continue
                    raise PersistenceError("Database persistence failed.") from None
                if isinstance(state, str) and state[:2] in {"23", "28", "42"}:
                    raise PersistenceError("Database persistence failed.") from None
                retryable = _transient(commit_error, connection)
                # A failed commit call may have committed: never issue a blind retry.
                unresolved = True
                _close(connection)
                connection = None
                outcome = _verify_uncertain(environment, prepared)
                if outcome == "identical":
                    return True, attempt
                if outcome == "conflict":
                    unresolved = False
                    raise PersistenceError("Existing run conflicts with the prepared extraction.")
                if not retryable:
                    raise UncertainCommitError("Commit outcome could not be safely retried.")
                if attempt == MAX_ATTEMPTS:
                    raise UncertainCommitError("Commit outcome remains unresolved.")
                time.sleep(0.1 * attempt)
                continue
            return False, attempt
        except UncertainCommitError:
            raise
        except LoaderError:
            if unresolved:
                raise UncertainCommitError("A previous commit outcome remains unresolved.") from None
            raise
        except Exception as error:
            retryable = _transient(error, connection)
            # Before commit, a transaction must be rolled back or discarded in full.
            if connection is not None:
                try:
                    connection.rollback()
                except Exception:
                    pass
            if retryable and attempt < MAX_ATTEMPTS:
                time.sleep(0.1 * attempt)
                continue
            if unresolved:
                raise UncertainCommitError("A previous commit outcome remains unresolved.") from None
            raise PersistenceError("Database persistence failed.") from None
        finally:
            _close(connection)
    if unresolved:
        raise UncertainCommitError("A previous commit outcome remains unresolved.")
    raise PersistenceError("Database persistence failed.")


def ingest(configuration, environment, *, allow_live_extraction=False):
    """Extract authorized dev data, validate it, and return safe execution details."""
    if environment != "dev" or allow_live_extraction is not True:
        raise PreparationError("Live extraction requires explicit authorization and the dev environment.")
    try:
        if schema.check_configuration(configuration):
            raise PreparationError("Configuration preflight failed.")
        elapsed_start = time.monotonic()
        run_id = uuid4()
        started_at = datetime.now(timezone.utc)
        extraction = extractor.extract_workouts(configuration)
        completed_at = datetime.now(timezone.utc)
        prepared = prepare_extraction(configuration, extraction, run_id, started_at, completed_at)
        try:
            replay, attempts = persist_run(environment, prepared)
        except UncertainCommitError as error:
            # This random application run UUID lets the owner inspect the
            # affected run locally without disclosing any Notion identifiers.
            error.run_id = run_id
            raise
        return {"status": "verified replay" if replay else "success", "environment": environment,
                "record_count": len(prepared.observations), "attempts": attempts,
                "elapsed_seconds": time.monotonic() - elapsed_start}
    except LoaderError:
        raise
    except Exception:
        raise LoaderError("Ingestion failed safely.") from None


class _SafeParser(argparse.ArgumentParser):
    """Avoid printing arbitrary argument values or configuration paths on errors."""

    def error(self, message):
        """Raise a fixed safe error instead of echoing invalid CLI arguments."""
        raise LoaderError("Invalid command arguments.")


def main(argv=None):
    """Run the authorized CLI and return zero only for verified ingestion success."""
    parser = _SafeParser(description="Load a validated Notion extraction into Bronze.")
    parser.add_argument("--environment", required=True, choices=("dev", "test"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--allow-live-extraction", action="store_true")
    try:
        args = parser.parse_args(argv)
        if args.environment != "dev" or not args.allow_live_extraction:
            raise LoaderError("Live extraction requires explicit authorization and the dev environment.")
        configuration = schema.load_configuration(Path(args.config))
        result = ingest(configuration, args.environment, allow_live_extraction=args.allow_live_extraction)
        print(f"{result['status']}: environment={result['environment']}, records={result['record_count']}, "
              f"attempts={result['attempts']}, elapsed={result['elapsed_seconds']:.2f}s")
        return 0
    except UncertainCommitError as error:
        run_id = getattr(error, "run_id", None)
        if isinstance(run_id, UUID):
            print(f"Ingestion outcome unresolved; local run reference: {run_id}.")
        else:
            print("Ingestion outcome unresolved; review the run before retrying.")
        return 1
    except Exception:
        print("Ingestion failed safely.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
