"""Owner-opted PostgreSQL reporting checks; ordinary collection never connects.

The synthetic publication test uses the existing Gold campaign inventory and
must run against an initially empty, isolated test database. Authorization
probes that could change state require an additional explicit opt-in and are
always rolled back. Development verification is a separate read-only procedure.
"""

from copy import deepcopy
from decimal import Decimal
import os
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from test_gold_integration import campaign, clean_campaign, fictional_data, gold


pytestmark = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_POSTGRES_TESTS") != "1"
    or os.environ.get("GYM_V2_RUN_REPORTING_TESTS") != "1",
    reason="Reporting tests require both PostgreSQL and reporting opt-ins.",
)
write_probe = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_REPORTING_WRITE_PROBES") != "1",
    reason="Rollback-protected authorization probes require separate owner approval.",
)
synthetic_campaign = pytest.mark.skipif(
    os.environ.get("GYM_V2_RUN_GOLD_TESTS") != "1",
    reason="The inventoried synthetic publication requires the Gold opt-in.",
)

APPROVED = ("daily_exercise_progression", "workout_duration", "publication_state")
PRIVATE_TABLES = (
    ("bronze", "ingestion_runs"), ("bronze", "source_records"),
    ("silver", "exercises"), ("silver", "workout_sessions"),
    ("silver", "exercise_entries"), ("silver", "measurement_versions"),
    ("silver", "relationship_history"), ("silver", "validation_issues"),
    ("silver", "processed_runs"),
)


def connect_reporting(database="gym_v2_test"):
    """Connect as the fixed test reporting role using owner's protected libpq setup."""
    # Refuse libpq service, password and endpoint overrides, just like the
    # existing runtime connector; the password file itself is read by libpq.
    if any(key.upper().startswith("PG") and key.upper() != "PGPASSFILE" for key in os.environ):
        raise RuntimeError("Conflicting PostgreSQL environment settings are not allowed.")
    passfile = os.environ.get("PGPASSFILE", "")
    if not passfile.strip() or "\x00" in passfile or not Path(passfile).is_absolute():
        raise RuntimeError("Configure an absolute protected PostgreSQL password-file location.")
    return psycopg.connect(
        host="localhost", hostaddr="127.0.0.1", port=5432, dbname=database,
        user="gym_v2_test_reporting", passfile=passfile, require_auth="scram-sha-256",
        sslmode="disable", gssencmode="disable", connect_timeout=5,
        options="-c search_path=pg_catalog -c statement_timeout=10000 -c lock_timeout=3000",
        application_name="gym_v2_reporting_test", autocommit=False,
    )


@pytest.fixture
def reporting_connection():
    """Refuse probes until the database, identity and local server are verified."""
    try:
        connection = connect_reporting()
    except Exception:
        pytest.fail("The reporting connection could not be established.", pytrace=False)
    try:
        identity = connection.execute(
            "SELECT current_database(), session_user, current_user, "
            "inet_server_addr() = '127.0.0.1'::inet, inet_server_port(), "
            "current_setting('server_version_num')::integer / 10000"
        ).fetchone()
        assert identity == ("gym_v2_test", "gym_v2_test_reporting", "gym_v2_test_reporting",
                            True, 5432, 18)
        assert not connection.autocommit
        connection.rollback()
        yield connection
    finally:
        connection.rollback()
        connection.close()


def assert_denied(connection, statement):
    """Require SQLSTATE 42501 and undo even an unexpectedly successful probe."""
    connection.execute("SAVEPOINT reporting_probe")
    error_code = None
    try:
        connection.execute(statement)
    except psycopg.Error as error:
        error_code = error.sqlstate
    finally:
        connection.execute("ROLLBACK TO SAVEPOINT reporting_probe")
        connection.execute("RELEASE SAVEPOINT reporting_probe")
    assert error_code == "42501", "The operation was not rejected for insufficient privilege."


def test_s01_reporting_connection_identity(reporting_connection):
    """S01: login and all identity checks happen before any other operation."""
    assert reporting_connection.execute("SELECT current_database(), session_user, current_user").fetchone() == (
        "gym_v2_test", "gym_v2_test_reporting", "gym_v2_test_reporting")


def test_s02_cross_environment_connect_denied(reporting_connection):
    """S02: only a database CONNECT denial proves isolation, not authentication failure."""
    # The protected credential configuration must authenticate this role for both
    # database names; otherwise this test fails without misclassifying the error.
    unexpected = None
    denied = False
    try:
        unexpected = connect_reporting("gym_v2_dev")
    except psycopg.Error as error:
        denied = error.sqlstate == "42501" or (
            error.sqlstate is None
            and 'permission denied for database "gym_v2_dev"' in str(error).lower()
        )
    finally:
        if unexpected is not None:
            unexpected.close()
    assert denied, "Opposite-database CONNECT denial was not established."


@synthetic_campaign
def test_s03_s05_approved_objects_return_synthetic_data(reporting_connection, campaign):
    """S03–S05: read independently expected rows, including the owner-secured view."""
    session = campaign.extraction["sources"]["workout_log"]["records"][0]
    session["properties"]["created_time"]["value"] = "2026-01-04T16:30:00Z"
    campaign.entry["properties"]["created_time"]["value"] = "2026-01-05T00:00:00Z"
    other = deepcopy(campaign.entry)
    other["page_id"] = str(uuid4())
    other["properties"]["set_1_weight"]["value"] = 50
    other["properties"]["created_time"]["value"] = "2026-01-05T00:05:00Z"
    campaign.extraction["sources"]["exercise_entries"]["records"].append(other)
    run_id = campaign.persist()
    assert gold.publish("test") is True
    # Fresh transaction sees the committed publication rather than a stale snapshot.
    reporting_connection.rollback()
    rows = reporting_connection.execute(
        "SELECT workout_session_id, exercise_id, weight_kg, reps, winning_entry_id, winning_set_number "
        "FROM gold.daily_exercise_progression WHERE workout_session_id = %s", (campaign.ids["workout_log"],)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][:4] == (campaign.ids["workout_log"], campaign.ids["exercise"], Decimal("60"), Decimal("8"))
    assert rows[0][4] == campaign.ids["exercise_entries"]
    assert rows[0][5] == 1
    assert reporting_connection.execute(
        "SELECT eligible_entry_count, timestamped_entry_count, duration_seconds, duration_status "
        "FROM gold.workout_duration WHERE workout_session_id = %s", (campaign.ids["workout_log"],)
    ).fetchall() == [(2, 2, Decimal("300"), "VALID")]
    assert reporting_connection.execute("SELECT source_run_id FROM gold.publication_state").fetchall() == [(run_id,)]
    assert not reporting_connection.execute(
        "SELECT has_table_privilege(current_user, 'gold.exercise_progression', 'SELECT')"
    ).fetchone()[0]


def test_s06_no_direct_progression_access(reporting_connection):
    """S06: the view does not require direct SELECT on its underlying table."""
    assert_denied(reporting_connection, "SELECT * FROM gold.exercise_progression LIMIT 0")


@pytest.mark.parametrize("schema,table", PRIVATE_TABLES)
def test_s07_no_bronze_or_silver_access(reporting_connection, schema, table):
    """S07: catalog OIDs check table and column privileges without schema USAGE."""
    row = reporting_connection.execute(
        "SELECT has_table_privilege(current_user, c.oid, 'SELECT'), "
        "has_any_column_privilege(current_user, c.oid, 'SELECT'), "
        "has_table_privilege(current_user, c.oid, 'INSERT'), "
        "has_table_privilege(current_user, c.oid, 'UPDATE'), "
        "has_table_privilege(current_user, c.oid, 'DELETE'), "
        "has_table_privilege(current_user, c.oid, 'TRUNCATE'), "
        "has_table_privilege(current_user, c.oid, 'REFERENCES'), "
        "has_table_privilege(current_user, c.oid, 'TRIGGER') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r','p')",
        (schema, table),
    ).fetchall()
    assert row == [(False,) * 8]
    assert_denied(reporting_connection, sql.SQL("SELECT * FROM {}.{} LIMIT 0").format(
        sql.Identifier(schema), sql.Identifier(table)))


@write_probe
@pytest.mark.parametrize("table", ("exercise_progression", "workout_duration", "publication_state"))
@pytest.mark.parametrize("operation", ("INSERT", "UPDATE", "DELETE", "TRUNCATE"))
def test_s08_base_table_writes_denied(reporting_connection, table, operation):
    """S08: valid DML in a read-write transaction must fail before changing data."""
    identifier = sql.Identifier("gold", table)
    if operation == "INSERT":
        # The singleton constraint would otherwise mask the privilege decision.
        # Leave this case pending until the approved isolated table is empty.
        if table == "publication_state" and reporting_connection.execute(
            "SELECT EXISTS (SELECT 1 FROM gold.publication_state)"
        ).fetchone()[0]:
            pytest.skip("The publication singleton probe requires an empty isolated test table.")
        # A complete valid row tests INSERT itself. An unexpected success is
        # immediately rolled back by the savepoint before the test fails.
        inserts = {
            "exercise_progression": "(workout_session_id, exercise_id, weight_kg, reps, winning_entry_id, "
                "winning_set_number, measurement_version, measurement_run_id) VALUES ("
                "'00000000-0000-4000-8000-000000000001'::uuid, '00000000-0000-4000-8000-000000000002'::uuid, "
                "60, 8, '00000000-0000-4000-8000-000000000003'::uuid, 1, 1, "
                "'00000000-0000-4000-8000-000000000004'::uuid)",
            "workout_duration": "(workout_session_id, eligible_entry_count, timestamped_entry_count, duration_status) "
                "VALUES ('00000000-0000-4000-8000-000000000001'::uuid, 0, 0, 'INSUFFICIENT_DATA')",
            "publication_state": "(singleton, source_run_id, source_started_at, source_completed_at, "
                "silver_processed_at, processed_run_count, progression_row_count, duration_row_count, published_at) "
                "VALUES (true, '00000000-0000-4000-8000-000000000004'::uuid, now(), now(), now(), 1, 0, 0, now())",
        }
        statement = sql.SQL("INSERT INTO {} ").format(identifier) + sql.SQL(inserts[table])
    elif operation == "UPDATE":
        column = "singleton" if table == "publication_state" else "workout_session_id"
        value = (sql.SQL("true") if table == "publication_state" else
                 sql.SQL("'00000000-0000-4000-8000-000000000001'::uuid"))
        statement = sql.SQL("UPDATE {} SET {} = {} WHERE false").format(identifier, sql.Identifier(column), value)
    elif operation == "DELETE":
        statement = sql.SQL("DELETE FROM {} WHERE false").format(identifier)
    else:
        statement = sql.SQL("TRUNCATE TABLE {}").format(identifier)
    assert_denied(reporting_connection, statement)


@write_probe
@pytest.mark.parametrize("statement", (
    "CREATE SCHEMA gym_v2_reporting_probe",
    "CREATE TABLE gold.gym_v2_reporting_probe (id integer)",
    "ALTER TABLE gold.workout_duration ADD COLUMN gym_v2_reporting_probe integer",
    "CREATE TEMP TABLE gym_v2_reporting_probe (id integer)",
    "CREATE ROLE gym_v2_reporting_probe NOLOGIN",
    "SET ROLE postgres", "SET ROLE gym_v2_test_owner", "SET ROLE gym_v2_test_runtime",
    "SET ROLE gym_v2_test_gold_runtime", "SET ROLE gym_v2_dev_reporting",
))
def test_s09_s11_creation_and_role_escalation_denied(reporting_connection, statement):
    """S09–S11: unauthorized DDL and role changes fail and are rolled back."""
    # A nonexistent opposite role cannot demonstrate a denied SET ROLE attempt.
    if statement == "SET ROLE gym_v2_dev_reporting" and not reporting_connection.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)",
        ("gym_v2_dev_reporting",),
    ).fetchone()[0]:
        pytest.skip("The opposite reporting role must exist before this probe can run.")
    assert_denied(reporting_connection, statement)


def test_s12_no_effective_grant_options(reporting_connection):
    """S12: check effective grant options, including column-level options."""
    assert reporting_connection.execute(
        "SELECT has_database_privilege(current_user, current_database(), 'CONNECT WITH GRANT OPTION'), "
        "has_schema_privilege(current_user, 'gold', 'USAGE WITH GRANT OPTION')"
    ).fetchone() == (False, False)
    rows = reporting_connection.execute(
        "SELECT c.relname, has_table_privilege(current_user, c.oid, 'SELECT WITH GRANT OPTION'), "
        "has_any_column_privilege(current_user, c.oid, 'SELECT WITH GRANT OPTION') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'gold' AND c.relname = ANY(%s) ORDER BY c.relname", (list(APPROVED),)
    ).fetchall()
    assert rows == [(name, False, False) for name in sorted(APPROVED)]


@write_probe
def test_s12_unauthorized_grant_leaves_acl_unchanged(reporting_connection):
    """S12: PostgreSQL may warn instead of raising when no grant is possible."""
    def acl():
        """Return the raw ACL for an unchanged-before-and-after comparison."""
        return reporting_connection.execute(
            "SELECT COALESCE(relacl::text, '') FROM pg_class "
            "WHERE oid = 'gold.workout_duration'::regclass"
        ).fetchone()[0]

    before = acl()
    reporting_connection.execute("SAVEPOINT reporting_probe")
    error_code = None
    after = None
    try:
        reporting_connection.execute("GRANT SELECT ON gold.workout_duration TO PUBLIC")
        after = acl()
    except psycopg.Error as error:
        error_code = error.sqlstate
    finally:
        reporting_connection.execute("ROLLBACK TO SAVEPOINT reporting_probe")
        reporting_connection.execute("RELEASE SAVEPOINT reporting_probe")
    assert error_code == "42501" or (error_code is None and after == before)


def test_reporting_effective_privilege_matrix(reporting_connection):
    """Verify the fixed test-role matrix without querying application row contents."""
    assert reporting_connection.execute(
        "SELECT has_database_privilege(current_user, current_database(), 'CONNECT'), "
        "has_database_privilege(current_user, current_database(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'TEMPORARY'), "
        "has_schema_privilege(current_user, 'gold', 'USAGE'), "
        "has_schema_privilege(current_user, 'gold', 'CREATE')"
    ).fetchone() == (True, False, False, True, False)
    rows = reporting_connection.execute(
        "SELECT c.relname, has_table_privilege(current_user, c.oid, 'SELECT'), "
        "has_table_privilege(current_user, c.oid, 'INSERT'), "
        "has_table_privilege(current_user, c.oid, 'UPDATE'), "
        "has_table_privilege(current_user, c.oid, 'DELETE'), "
        "has_table_privilege(current_user, c.oid, 'TRUNCATE'), "
        "has_table_privilege(current_user, c.oid, 'REFERENCES'), "
        "has_table_privilege(current_user, c.oid, 'TRIGGER') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'gold' AND c.relkind IN ('r','p','v','m','f') ORDER BY c.relname"
    ).fetchall()
    assert rows == [(name, name in APPROVED, False, False, False, False, False, False)
                    for name in sorted((*APPROVED, "exercise_progression"))]


def test_reporting_role_attributes_memberships_and_ownership(reporting_connection):
    """Check escalation and ownership without reading application records."""
    assert reporting_connection.execute(
        "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
        "FROM pg_roles WHERE rolname = current_user"
    ).fetchone() == (True, False, False, False, False, False)
    assert reporting_connection.execute(
        "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.rolname = current_user "
        "WHERE m.member = r.oid OR m.roleid = r.oid"
    ).fetchone() == (0,)
    assert reporting_connection.execute(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE n.nspname IN ('bronze', 'silver', 'gold') AND r.rolname = current_user"
    ).fetchone() == (0,)
    assert reporting_connection.execute(
        "SELECT has_database_privilege(current_user, 'gym_v2_dev', 'CONNECT')"
    ).fetchone() == (False,)


def test_no_column_privileges_on_unapproved_objects(reporting_connection):
    """Column-level grants cannot silently expose otherwise prohibited objects."""
    rows = reporting_connection.execute(
        "SELECT n.nspname, c.relname, "
        "has_any_column_privilege(current_user, c.oid, 'SELECT'), "
        "has_any_column_privilege(current_user, c.oid, 'INSERT'), "
        "has_any_column_privilege(current_user, c.oid, 'UPDATE'), "
        "has_any_column_privilege(current_user, c.oid, 'REFERENCES') "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname IN ('bronze', 'silver', 'gold') AND c.relkind IN ('r','p','v','m','f') "
        "ORDER BY n.nspname, c.relname"
    ).fetchall()
    assert len(rows) == 13
    for schema, name, select, insert, update, references in rows:
        assert select == (schema == "gold" and name in APPROVED)
        assert (insert, update, references) == (False, False, False)
