"""Offline connection-contract checks using fictional values and a mocked driver."""

import builtins
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import traceback
from unittest.mock import MagicMock, Mock

import psycopg
import pytest

from scripts import database


@pytest.fixture
def connection_case(monkeypatch):
    """Provide fresh environment/driver doubles; never inspect real PG settings."""
    # Rebinding the mapping avoids reading or copying actual credential variables.
    environment = {"PGPASSFILE": str(Path(Path.cwd().anchor) / "fictional.pgpass")}
    monkeypatch.setattr(database.os, "environ", environment)
    connection = MagicMock(name="fictional_connection")
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("gym_v2_test", "gym_v2_test_runtime", "gym_v2_test_runtime")
    driver = Mock(return_value=connection)
    monkeypatch.setattr(database.psycopg, "connect", driver)
    return SimpleNamespace(env=environment, connection=connection, cursor=cursor, driver=driver)


@pytest.mark.parametrize("environment, expected_database, expected_role", [
    ("dev", "gym_v2_dev", "gym_v2_dev_runtime"),
    ("test", "gym_v2_test", "gym_v2_test_runtime"),
])
def test_b01_explicit_connection_parameters(connection_case, environment, expected_database, expected_role):
    """Require the approved identity, loopback endpoint, credentials, and idle transaction state."""
    case = connection_case
    case.cursor.fetchone.return_value = (expected_database, expected_role, expected_role)
    before = deepcopy(case.env)
    assert database.connect_database(environment) is case.connection
    case.driver.assert_called_once_with(
        host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname=expected_database, user=expected_role, passfile=case.env["PGPASSFILE"],
        require_auth="scram-sha-256", sslmode="disable", gssencmode="disable",
        connect_timeout=5, options="-c search_path=pg_catalog",
        application_name="gym_data_pipeline_v2", client_encoding="UTF8", autocommit=False,
    )
    case.cursor.execute.assert_called_once_with(
        "SELECT pg_catalog.current_database(), session_user, current_user"
    )
    case.connection.rollback.assert_called_once_with()
    case.connection.commit.assert_not_called()
    case.connection.close.assert_not_called()
    assert case.env == before


@pytest.mark.parametrize("environment,expected_database,expected_role", [
    ("dev", "gym_v2_dev", "gym_v2_dev_gold_runtime"),
    ("test", "gym_v2_test", "gym_v2_test_gold_runtime"),
])
def test_gold_connection_uses_only_the_dedicated_verified_runtime(
        connection_case, environment, expected_database, expected_role):
    """Gold selects its restricted role while retaining every connection safeguard."""
    case = connection_case
    case.cursor.fetchone.return_value = (expected_database, expected_role, expected_role)
    before = deepcopy(case.env)
    assert database.connect_database(environment, role="gold") is case.connection
    case.driver.assert_called_once_with(
        host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname=expected_database, user=expected_role, passfile=case.env["PGPASSFILE"],
        require_auth="scram-sha-256", sslmode="disable", gssencmode="disable",
        connect_timeout=5, options="-c search_path=pg_catalog",
        application_name="gym_data_pipeline_v2", client_encoding="UTF8", autocommit=False,
    )
    case.cursor.execute.assert_called_once_with(
        "SELECT pg_catalog.current_database(), session_user, current_user"
    )
    case.connection.rollback.assert_called_once_with()
    case.connection.commit.assert_not_called()
    case.connection.close.assert_not_called()
    assert case.env == before


@pytest.mark.parametrize("role", [None, "", "Gold", "admin", "postgres", True, 1, [], {}])
def test_invalid_runtime_role_fails_before_credential_or_driver_access(connection_case, role):
    """An arbitrary or administrator role cannot be selected through the connection API."""
    connection_case.env.clear()
    with pytest.raises(database.DatabaseConnectionError, match="runtime connection role"):
        database.connect_database("test", role=role)
    connection_case.driver.assert_not_called()


def test_gold_connection_rejects_pipeline_role_identity(connection_case):
    """The database must confirm the requested Gold identity before returning a connection."""
    with pytest.raises(database.DatabaseConnectionError, match="could not be verified"):
        database.connect_database("test", role="gold")
    connection_case.connection.close.assert_called_once_with()
    connection_case.connection.commit.assert_not_called()


@pytest.mark.parametrize("environment", [None, "", "DEV", "production", False, 1, [], {}])
def test_b12_invalid_environment_never_opens_connection(connection_case, environment):
    """Reject unsupported values before any driver or credential handling can occur."""
    connection_case.env.clear()
    with pytest.raises(database.DatabaseConnectionError, match="explicit supported"):
        database.connect_database(environment)
    connection_case.driver.assert_not_called()


def test_b12_environment_argument_has_no_default(connection_case):
    """Omitting the environment cannot silently select development or test."""
    with pytest.raises(TypeError):
        database.connect_database()
    connection_case.driver.assert_not_called()


@pytest.mark.parametrize("passfile", [None, "", "   ", "relative.pgpass", 123, "\x00"])
def test_password_file_location_is_explicit_and_absolute(connection_case, passfile):
    """Reject missing/malformed locations without opening a fallback credential source."""
    if passfile is None:
        connection_case.env.clear()
    else:
        connection_case.env["PGPASSFILE"] = passfile
    with pytest.raises(database.DatabaseConnectionError, match="absolute.*password-file"):
        database.connect_database("test")
    connection_case.driver.assert_not_called()


@pytest.mark.parametrize("setting", [
    "PGPASSWORD", "PGSERVICE", "PGSERVICEFILE", "PGHOSTADDR", "PGOPTIONS", "PGHOST",
    "PGPORT", "PGDATABASE", "PGUSER", "PGSSLMODE", "PGCONNECT_TIMEOUT", "PGTZ",
    "PGCLIENTENCODING", "PGSYSCONFDIR", "PGAPPNAME", "PG_FUTURE_OVERRIDE",
])
def test_conflicting_libpq_settings_fail_closed(connection_case, setting):
    """Reject overrides, including future PG-prefixed settings, without echoing their values."""
    connection_case.env[setting] = "fictional_sensitive_override"
    before = deepcopy(connection_case.env)
    with pytest.raises(database.DatabaseConnectionError, match="Conflicting") as caught:
        database.connect_database("test")
    assert "fictional_sensitive_override" not in str(caught.value)
    assert connection_case.env == before
    connection_case.driver.assert_not_called()


def test_python_never_opens_or_parses_password_file(connection_case, monkeypatch):
    """Allow the mocked driver to receive a path while forbidding Python file access."""
    def blocked(*args, **kwargs):
        """Fail if connection preparation tries to open a credential file."""
        pytest.fail("Unexpected Python file access.")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "open", blocked)
        guard.setattr(Path, "open", blocked)
        guard.setattr(Path, "read_text", blocked)
        assert database.connect_database("test") is connection_case.connection


@pytest.mark.parametrize("error_type", [psycopg.OperationalError, RuntimeError, PermissionError])
def test_b02_connection_failures_are_sanitized(connection_case, capsys, error_type):
    """Suppress fictional sensitive exception details in messages, tracebacks, and console output."""
    secrets = ("fictional_password", "C:/fictional/private.pgpass", "postgresql://fictional_user")
    connection_case.driver.side_effect = error_type(" ".join(secrets))
    with pytest.raises(database.DatabaseConnectionError, match="could not be verified") as caught:
        database.connect_database("test")
    formatted = "".join(traceback.format_exception(caught.value))
    assert all(secret not in formatted for secret in secrets)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    output = capsys.readouterr()
    assert output.out == output.err == ""


@pytest.mark.parametrize("identity", [
    ("gym_v2_dev", "gym_v2_test_runtime", "gym_v2_test_runtime"),
    ("gym_v2_test", "postgres", "gym_v2_test_runtime"),
    ("gym_v2_test", "gym_v2_test_runtime", "gym_v2_test_owner"),
    ("gym_v2_test", "gym_v2_test_runtime"), None, "fictional_sensitive_identity",
])
def test_identity_mismatch_closes_connection(connection_case, identity):
    """Reject incomplete or elevated identities and release the connection before returning failure."""
    connection_case.cursor.fetchone.return_value = identity
    with pytest.raises(database.DatabaseConnectionError, match="could not be verified") as caught:
        database.connect_database("test")
    assert "fictional_sensitive_identity" not in str(caught.value)
    connection_case.connection.close.assert_called_once_with()
    connection_case.connection.commit.assert_not_called()


@pytest.mark.parametrize("stage", ["execute", "fetchone", "rollback", "cursor_exit"])
def test_identity_probe_or_cleanup_failure_closes_safely(connection_case, stage):
    """A failed probe or transaction reset cannot leave a usable-looking connection behind."""
    error = RuntimeError("fictional_sensitive_driver_detail")
    if stage == "cursor_exit":
        connection_case.connection.cursor.return_value.__exit__.side_effect = error
    elif stage == "rollback":
        connection_case.connection.rollback.side_effect = error
    else:
        getattr(connection_case.cursor, stage).side_effect = error
    with pytest.raises(database.DatabaseConnectionError, match="could not be verified") as caught:
        database.connect_database("test")
    assert "fictional_sensitive_driver_detail" not in str(caught.value)
    connection_case.connection.close.assert_called_once_with()


def test_close_failure_cannot_replace_sanitized_error(connection_case):
    """Preserve safe failure even if the driver also fails while closing a rejected connection."""
    connection_case.cursor.fetchone.return_value = None
    connection_case.connection.close.side_effect = RuntimeError("fictional_sensitive_close_error")
    with pytest.raises(database.DatabaseConnectionError, match="could not be verified") as caught:
        database.connect_database("test")
    assert "fictional_sensitive_close_error" not in str(caught.value)
