"""Opt-in PostgreSQL checks using synthetic records; ordinary pytest never connects."""

from copy import deepcopy
from datetime import datetime, timezone
import os
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
import pytest

from scripts.database import DatabaseConnectionError, connect_database


# Reading this opt-in flag does not inspect credentials. All connection and file
# operations are inside skipped tests/fixtures, never at import or collection.
pytestmark = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_POSTGRES_TESTS") != "1",
    reason="Owner opt-in required: GYM_V2_RUN_POSTGRES_TESTS=1.",
)
STARTED = datetime(2026, 1, 3, 0, 0, tzinfo=timezone.utc)
COMPLETED = datetime(2026, 1, 3, 0, 1, tzinfo=timezone.utc)
CREATED = "2026-01-02T03:04:05.000Z"
EDITED = "2026-01-02T03:14:05.000Z"


def verify_test_target(connection):
    """Refuse writes unless an independent probe confirms the test database/runtime role."""
    identity = connection.execute(
        "SELECT pg_catalog.current_database(), session_user, current_user"
    ).fetchone()
    if identity != ("gym_v2_test", "gym_v2_test_runtime", "gym_v2_test_runtime") or connection.autocommit:
        raise AssertionError("Refusing writes outside the transactional test runtime connection.")


@pytest.fixture
def test_connection():
    """Provide a verified test-only connection; roll back every ordinary fixture write."""
    connection = connect_database("test")
    try:
        verify_test_target(connection)
        connection.execute("SET LOCAL lock_timeout = '3s'")
        connection.execute("SET LOCAL statement_timeout = '10s'")
        yield connection
    finally:
        try:
            connection.rollback()
        finally:
            connection.close()


@pytest.fixture
def run_id(test_connection):
    """Insert one fictional run within the fixture transaction, never a committed real run."""
    identifier = uuid4()
    test_connection.execute(
        "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at) VALUES (%s, %s, %s)",
        (identifier, STARTED, COMPLETED),
    )
    return identifier


@pytest.fixture
def extracted_sources():
    """Specify all three extractor-shaped sources independently of production constants."""
    # Fictional IDs and values deliberately include incomplete sets, Set 3,
    # checkbox changes, rich text, relations, and optional archive/trash flags.
    return {
        "exercise_entries": {
            "database_id": "21000000-0000-4000-8000-000000000001",
            "data_source_id": "11000000-0000-4000-8000-000000000001",
            "record": {
                "page_id": "31000000-0000-4000-8000-000000000001",
                "created_time": CREATED, "last_edited_time": EDITED,
                "parent": {"type": "data_source_id", "data_source_id": "11000000-0000-4000-8000-000000000001"},
                "archived": False, "is_archived": False, "in_trash": False,
                "properties": {
                    "workout_log": {"id": "rel-log", "type": "relation", "value": [{"id": "31000000-0000-4000-8000-000000000002"}]},
                    "exercise": {"id": "rel-ex", "type": "relation", "value": [{"id": "31000000-0000-4000-8000-000000000003"}]},
                    "set_1_weight": {"id": "w1", "type": "number", "value": 60.5},
                    "set_1_reps": {"id": "r1", "type": "number", "value": None},
                    "set_2_weight": {"id": "w2", "type": "number", "value": None},
                    "set_2_reps": {"id": "r2", "type": "number", "value": 8},
                    "set_3_weight": {"id": "w3", "type": "number", "value": 72.5},
                    "set_3_reps": {"id": "r3", "type": "number", "value": 4},
                    "created_time": {"id": "ct", "type": "created_time", "value": CREATED},
                    "completed": {"id": "done", "type": "checkbox", "value": False},
                    "treadmill_km": {"id": "km", "type": "number", "value": 1.25},
                },
            },
        },
        "workout_log": {
            "database_id": "21000000-0000-4000-8000-000000000002",
            "data_source_id": "11000000-0000-4000-8000-000000000002",
            "record": {
                "page_id": "31000000-0000-4000-8000-000000000002",
                "created_time": CREATED, "last_edited_time": EDITED,
                "parent": {"type": "data_source_id", "data_source_id": "11000000-0000-4000-8000-000000000002"},
                "is_archived": True, "in_trash": False,
                "properties": {
                    "session_name": {"id": "title", "type": "title", "value": [
                        {"type": "text", "text": {"content": "Fictional session 🏋️", "link": None},
                         "plain_text": "Fictional session 🏋️", "annotations": {"bold": True}, "href": None},
                    ]},
                    "created_time": {"id": "ct", "type": "created_time", "value": CREATED},
                },
            },
        },
        "exercise": {
            "database_id": "21000000-0000-4000-8000-000000000003",
            "data_source_id": "11000000-0000-4000-8000-000000000003",
            "record": {
                "page_id": "31000000-0000-4000-8000-000000000003",
                "created_time": CREATED, "last_edited_time": EDITED,
                "parent": {"type": "data_source_id", "data_source_id": "11000000-0000-4000-8000-000000000003"},
                "archived": False,
                "properties": {"exercise_name": {"id": "title", "type": "title", "value": [
                    {"type": "text", "text": {"content": "Fictional press"},
                     "plain_text": "Fictional press", "annotations": {"italic": True}, "href": None},
                ]}},
            },
        },
    }


def insert_record(connection, identifier, source_name, source):
    """Insert one synthetic observation as a test utility, not a production ingestion loader."""
    verify_test_target(connection)
    record = source["record"]
    connection.execute(
        """INSERT INTO bronze.source_records
           (run_id, page_id, source_name, database_id, data_source_id,
            source_created_at, source_last_edited_at, payload)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (identifier, UUID(record["page_id"]), source_name, UUID(source["database_id"]),
         UUID(source["data_source_id"]), datetime.fromisoformat(record["created_time"].replace("Z", "+00:00")),
         datetime.fromisoformat(record["last_edited_time"].replace("Z", "+00:00")), Jsonb(record)),
    )


@pytest.mark.parametrize("environment, expected_database, expected_role", [
    ("dev", "gym_v2_dev", "gym_v2_dev_runtime"),
    ("test", "gym_v2_test", "gym_v2_test_runtime"),
])
def test_b01_runtime_identity(environment, expected_database, expected_role):
    """Check both identities using read-only transactions, including development."""
    connection = connect_database(environment)
    try:
        connection.execute("SET TRANSACTION READ ONLY")
        assert connection.execute(
            "SELECT pg_catalog.current_database(), session_user, current_user"
        ).fetchone() == (expected_database, expected_role, expected_role)
        # host() omits the network-mask suffix that inet-to-text can include.
        assert connection.execute("SELECT host(inet_server_addr()), inet_server_port()").fetchone() == ("127.0.0.1", 5432)
    finally:
        connection.rollback()
        connection.close()


def test_b02_invalid_password_file_fails_safely(tmp_path, monkeypatch, capsys):
    """Require a specific password rejection and safe public error; restore credentials and remove the fake file."""
    # A working control prevents an unavailable server from passing this negative test.
    try:
        with connect_database("test") as control:
            control.execute("SET TRANSACTION READ ONLY")
            verify_test_target(control)
    except psycopg.Error:
        raise AssertionError("The test-runtime control connection could not be verified.") from None

    fictional_file = tmp_path / "fictional-invalid.pgpass"
    try:
        try:
            fictional_file.write_text(
                "localhost:5432:gym_v2_test:gym_v2_test_runtime:FICTIONAL_INVALID_" + uuid4().hex + "\n",
                encoding="utf-8",
            )
            fictional_file.chmod(0o600)
        except OSError:
            raise AssertionError("The fictional password-file fixture could not be prepared.") from None

        # Restore the original setting even if either rejection check fails.
        with monkeypatch.context() as fictional_environment:
            fictional_environment.setenv("PGPASSFILE", str(fictional_file))
            authentication_rejected = False
            unexpected_connection = None
            try:
                unexpected_connection = psycopg.connect(
                    host="localhost", hostaddr="127.0.0.1", port=5432,
                    dbname="gym_v2_test", user="gym_v2_test_runtime", passfile=str(fictional_file),
                    require_auth="scram-sha-256", sslmode="disable", gssencmode="disable",
                    connect_timeout=5, options="-c search_path=pg_catalog",
                    application_name="gym_data_pipeline_v2", client_encoding="UTF8", autocommit=False,
                )
            except psycopg.Error as error:
                # Libpq may omit SQLSTATE during connection establishment. Only
                # that case permits specific server wording; never echo it.
                authentication_rejected = error.sqlstate == "28P01" or (
                    error.sqlstate is None and "password authentication failed for user" in str(error).lower()
                )
            except Exception:
                # Other failures provide no invalid-password evidence.
                pass
            finally:
                if unexpected_connection is not None:
                    try:
                        unexpected_connection.close()
                    except Exception:
                        pass
            if not authentication_rejected:
                raise AssertionError("Expected a specific PostgreSQL invalid-password rejection.") from None

            # Check the public boundary separately; comparing a fixed message
            # avoids exposing an unexpected exception through pytest's assertions.
            public_error_is_safe = False
            unexpected_connection = None
            try:
                unexpected_connection = connect_database("test")
            except DatabaseConnectionError as error:
                public_error_is_safe = str(error) == "Database connection could not be verified."
            except Exception:
                pass
            finally:
                if unexpected_connection is not None:
                    try:
                        unexpected_connection.close()
                    except Exception:
                        pass
            if not public_error_is_safe:
                raise AssertionError("Expected the fixed, sanitized public connection failure.") from None

            output = capsys.readouterr()
            if output.out or output.err:
                raise AssertionError("The invalid-password checks unexpectedly produced output.") from None
    finally:
        try:
            fictional_file.unlink(missing_ok=True)
        except OSError:
            raise AssertionError("The fictional password-file fixture requires local cleanup.") from None


@pytest.mark.parametrize("environment, other_database, runtime_role", [
    ("dev", "gym_v2_test", "gym_v2_dev_runtime"),
    ("test", "gym_v2_dev", "gym_v2_test_runtime"),
])
def test_b03_cross_environment_connect_denied(environment, other_database, runtime_role):
    """Require a CONNECT denial, not just a missing password or another connection error."""
    connection = connect_database(environment)
    try:
        connection.execute("SET TRANSACTION READ ONLY")
        assert connection.execute(
            "SELECT has_database_privilege(current_user, %s, 'CONNECT')", (other_database,)
        ).fetchone() == (False,)
    finally:
        connection.rollback()
        connection.close()

    # The owner supplies explicit cross-database password-file entries. Without
    # them, authentication failure is not evidence that CONNECT was denied.
    unexpected_connection = None
    denied = False
    try:
        unexpected_connection = psycopg.connect(
            host="localhost", hostaddr="127.0.0.1", port=5432,
            dbname=other_database, user=runtime_role, passfile=os.environ["PGPASSFILE"],
            require_auth="scram-sha-256", sslmode="disable", gssencmode="disable",
            connect_timeout=5, options="-c search_path=pg_catalog", autocommit=False,
        )
    except psycopg.Error as error:
        # Libpq connection failures may not retain a structured SQLSTATE. Use
        # specific server wording internally without echoing the raw exception.
        message = str(error).lower()
        denied = error.sqlstate == "42501" or (
            "permission denied for database" in message and "connect privilege" in message
        )
    finally:
        if unexpected_connection is not None:
            unexpected_connection.close()
    assert denied, "Expected a CONNECT denial; check local negative-test password-file entries."


@pytest.mark.parametrize("source_name, expected_page, expected_database, expected_source", [
    ("exercise_entries", "31000000-0000-4000-8000-000000000001", "21000000-0000-4000-8000-000000000001", "11000000-0000-4000-8000-000000000001"),
    ("workout_log", "31000000-0000-4000-8000-000000000002", "21000000-0000-4000-8000-000000000002", "11000000-0000-4000-8000-000000000002"),
    ("exercise", "31000000-0000-4000-8000-000000000003", "21000000-0000-4000-8000-000000000003", "11000000-0000-4000-8000-000000000003"),
])
def test_b04_complete_payload_and_typed_lineage(test_connection, run_id, extracted_sources,
                                              source_name, expected_page, expected_database, expected_source):
    """Compare JSONB and typed metadata to independently specified values for all sources."""
    source = extracted_sources[source_name]
    before = deepcopy(source)
    insert_record(test_connection, run_id, source_name, source)
    row = test_connection.execute(
        """SELECT page_id, source_name, database_id, data_source_id,
                  source_created_at, source_last_edited_at, payload
           FROM bronze.source_records WHERE run_id = %s AND page_id = %s""",
        (run_id, UUID(expected_page)),
    ).fetchone()
    assert row[:6] == (
        UUID(expected_page), source_name, UUID(expected_database), UUID(expected_source),
        datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        datetime(2026, 1, 2, 3, 14, 5, tzinfo=timezone.utc),
    )
    assert row[6] == before["record"]
    assert UUID(row[6]["page_id"]) == row[0]
    assert UUID(row[6]["parent"]["data_source_id"]) == row[3]
    assert source == before
    if source_name == "exercise_entries":
        properties = row[6]["properties"]
        assert properties["set_1_weight"]["value"] == 60.5
        assert properties["set_1_reps"]["value"] is None
        assert properties["set_2_weight"]["value"] is None
        assert properties["set_2_reps"]["value"] == 8
        assert properties["set_3_weight"]["value"] == 72.5
        assert properties["set_3_reps"]["value"] == 4
        assert properties["completed"]["value"] is False
        assert properties["treadmill_km"]["value"] == 1.25
    recorded_at = test_connection.execute(
        "SELECT recorded_at, CURRENT_TIMESTAMP FROM bronze.ingestion_runs WHERE run_id = %s", (run_id,)
    ).fetchone()
    assert recorded_at[0] == recorded_at[1]
    assert recorded_at[0].utcoffset() is not None


def test_b05_duplicate_page_within_run_rejected(test_connection, run_id, extracted_sources):
    """Require the composite primary key to reject a second observation in the same run."""
    source = extracted_sources["exercise_entries"]
    insert_record(test_connection, run_id, "exercise_entries", source)
    with pytest.raises(psycopg.errors.UniqueViolation) as caught:
        with test_connection.transaction():
            insert_record(test_connection, run_id, "exercise_entries", source)
    assert caught.value.sqlstate == "23505"
    assert test_connection.execute(
        "SELECT count(*) FROM bronze.source_records WHERE run_id = %s", (run_id,)
    ).fetchone() == (1,)


def test_b06_same_page_in_different_runs_retained(test_connection, run_id, extracted_sources):
    """Permit repeated source observations across runs without deduplicating history here."""
    second_run = uuid4()
    test_connection.execute(
        "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at) VALUES (%s, %s, %s)",
        (second_run, STARTED, COMPLETED),
    )
    for identifier in (run_id, second_run):
        insert_record(test_connection, identifier, "exercise_entries", extracted_sources["exercise_entries"])
    assert test_connection.execute(
        "SELECT count(*) FROM bronze.source_records WHERE run_id IN (%s, %s)", (run_id, second_run)
    ).fetchone() == (2,)


def test_b07_failed_run_is_absent_from_separate_transaction(extracted_sources):
    """Force failure after an insert, then check both tables from a separate connection."""
    identifier = uuid4()
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with connect_database("test") as writer:
            verify_test_target(writer)
            writer.execute(
                "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at) VALUES (%s, %s, %s)",
                (identifier, STARTED, COMPLETED),
            )
            insert_record(writer, identifier, "exercise_entries", extracted_sources["exercise_entries"])
            insert_record(writer, identifier, "fictional_unsupported_source", extracted_sources["exercise"])
    assert caught.value.sqlstate == "23514"
    with connect_database("test") as observer:
        verify_test_target(observer)
        for table in ("ingestion_runs", "source_records"):
            assert observer.execute(
                sql.SQL("SELECT count(*) FROM bronze.{} WHERE run_id = %s").format(sql.Identifier(table)),
                (identifier,),
            ).fetchone() == (0,)


@pytest.mark.parametrize("statement", [
    "CREATE TABLE bronze.synthetic_permission_probe (value integer)",
    "DROP TABLE bronze.source_records",
    "ALTER TABLE bronze.source_records ADD COLUMN synthetic_permission_probe integer",
])
def test_b08_runtime_ddl_denied_with_rollback(test_connection, statement):
    """Require SQLSTATE 42501; a savepoint protects existing objects even if permission is wrong."""
    with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
        with test_connection.transaction():
            test_connection.execute(statement)
            # An unexpected success must roll back, not release the savepoint.
            raise AssertionError("Unauthorized DDL unexpectedly succeeded.")
    assert caught.value.sqlstate == "42501"


def test_b10_unknown_run_foreign_key_rejected(test_connection, extracted_sources):
    """Require a real foreign-key violation for a record whose run was never inserted."""
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as caught:
        with test_connection.transaction():
            insert_record(test_connection, uuid4(), "exercise", extracted_sources["exercise"])
    assert caught.value.sqlstate == "23503"


@pytest.mark.parametrize("statement", [
    "UPDATE bronze.ingestion_runs SET started_at = started_at WHERE run_id = %s",
    "UPDATE bronze.source_records SET payload = payload WHERE run_id = %s",
    "DELETE FROM bronze.ingestion_runs WHERE run_id = %s",
    "DELETE FROM bronze.source_records WHERE run_id = %s",
    "TRUNCATE bronze.source_records",
    "TRUNCATE bronze.ingestion_runs, bronze.source_records",
])
def test_b11_runtime_mutation_denied_with_rollback(test_connection, run_id, extracted_sources, statement):
    """Check both tables; every destructive probe is inside a rollback-protected savepoint."""
    insert_record(test_connection, run_id, "exercise", extracted_sources["exercise"])
    with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
        with test_connection.transaction():
            test_connection.execute(statement, (run_id,) if "%s" in statement else None)
            raise AssertionError("Unauthorized mutation unexpectedly succeeded.")
    assert caught.value.sqlstate == "42501"


@pytest.mark.parametrize("environment", ["dev", "test"])
@pytest.mark.parametrize("owner_role", ["gym_v2_dev_owner", "gym_v2_test_owner"])
def test_both_runtime_roles_cannot_assume_either_owner(environment, owner_role):
    """Use read-only transactions and rollback to test owner-role denial in both environments."""
    connection = connect_database(environment)
    try:
        connection.execute("SET TRANSACTION READ ONLY")
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as caught:
            with connection.transaction():
                connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(owner_role)))
                raise AssertionError("Owner-role assumption unexpectedly succeeded.")
        assert caught.value.sqlstate == "42501"
    finally:
        connection.rollback()
        connection.close()


def test_timestamp_order_constraint(test_connection):
    """Reject an extraction end before its start without introducing other time rules."""
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with test_connection.transaction():
            test_connection.execute(
                "INSERT INTO bronze.ingestion_runs (run_id, started_at, extraction_completed_at) VALUES (%s, %s, %s)",
                (uuid4(), COMPLETED, STARTED),
            )
    assert caught.value.sqlstate == "23514"


@pytest.mark.parametrize("invalid_source", ["", "Exercise", "fictional_other_source"])
def test_source_name_constraint(test_connection, run_id, extracted_sources, invalid_source):
    """Allow only the three approved source names, independently of Python constants."""
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with test_connection.transaction():
            insert_record(test_connection, run_id, invalid_source, extracted_sources["exercise"])
    assert caught.value.sqlstate == "23514"


@pytest.mark.parametrize("payload", [[], "fictional scalar", 1, True, None])
def test_payload_must_be_json_object(test_connection, run_id, payload):
    """Reject JSON arrays/scalars/null; JSON null differs from SQL NULL."""
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with test_connection.transaction():
            test_connection.execute(
                """INSERT INTO bronze.source_records VALUES (%s, %s, 'exercise', %s, %s, %s, %s, %s)""",
                (run_id, uuid4(), UUID("21000000-0000-4000-8000-000000000003"),
                 UUID("11000000-0000-4000-8000-000000000003"), STARTED, STARTED, Jsonb(payload)),
            )
    assert caught.value.sqlstate == "23514"
