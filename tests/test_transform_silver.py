"""Offline checks for the Silver orchestration security boundaries."""

from unittest.mock import Mock

import pytest

from scripts import transform_silver as silver


def test_development_requires_explicit_authorization_before_connecting(monkeypatch):
    """A missing safeguard must prevent even an attempted database connection."""
    connect = Mock()
    monkeypatch.setattr(silver, "connect_database", connect)
    with pytest.raises(silver.SilverTransformError):
        silver.transform("dev")
    connect.assert_not_called()


@pytest.mark.parametrize("environment", ["", "production", None, 1])
def test_invalid_environment_is_rejected_without_connecting(monkeypatch, environment):
    """A malformed environment cannot redirect the processor to another database."""
    connect = Mock()
    monkeypatch.setattr(silver, "connect_database", connect)
    with pytest.raises(silver.SilverTransformError):
        silver.transform(environment)
    connect.assert_not_called()


def test_cli_rejects_development_without_authorization(monkeypatch, capsys):
    """The CLI must reject an unauthorized run without creating a connection."""
    connect = Mock()
    monkeypatch.setattr(silver, "connect_database", connect)
    assert silver.main(["--environment", "dev"]) != 0
    connect.assert_not_called()
    captured = capsys.readouterr()
    assert "authorization" in (captured.out + captured.err).lower()


def test_cli_sanitizes_operational_exceptions(monkeypatch, capsys):
    """Driver details, identifiers, and arbitrary exception text are not disclosed."""
    sentinel = "fictional-secret-credential-and-identifier"
    def fail(*args, **kwargs):
        """Raise a fictional sensitive error for any connection arguments."""
        raise RuntimeError(sentinel)
    monkeypatch.setattr(silver, "_load_transform", lambda: "SELECT 1")
    monkeypatch.setattr(silver, "connect_database", fail)
    assert silver.main(["--environment", "test"]) != 0
    captured = capsys.readouterr()
    assert sentinel not in captured.out + captured.err


class FakeResult:
    """Supply a deliberately small database result for orchestration-only checks."""

    def __init__(self, row):
        """Store the simulated single-row result for later retrieval."""
        self.row = row

    def fetchone(self):
        """Return the configured row or None for an empty result."""
        return self.row


class FakeConnection:
    """Record operations without imitating PostgreSQL transaction behavior."""

    def __init__(self, run_id=None, commit_fails=False):
        """Configure a synthetic selected run and an optional commit failure."""
        self.run_id = run_id
        self.commit_fails = commit_fails
        self.events = []

    def execute(self, sql, parameters=None):
        """Record SQL and return the synthetic row needed by the controller."""
        self.events.append(("execute", sql, parameters))
        if "pg_try_advisory_xact_lock" in sql:
            return FakeResult((True,))
        if "FROM bronze.ingestion_runs AS b" in sql:
            return FakeResult((self.run_id,) if self.run_id else None)
        return FakeResult(None)

    def commit(self):
        """Record a commit and raise a fictional error when configured."""
        self.events.append(("commit",))
        if self.commit_fails:
            raise RuntimeError("fictional-sensitive-driver-detail")

    def rollback(self):
        """Record rollback without simulating a real transaction."""
        self.events.append(("rollback",))

    def close(self):
        """Record connection closure for the lifecycle assertion."""
        self.events.append(("close",))


def test_each_run_uses_a_new_transaction_and_final_audit(monkeypatch):
    """The controller commits one run and audits again on an independent connection."""
    first = FakeConnection("f0000000-0000-4000-8000-000000000001")
    second = FakeConnection()
    connections = iter([first, second])
    monkeypatch.setattr(silver, "_load_transform", lambda: "fictional reviewed SQL")
    monkeypatch.setattr(silver, "connect_database", lambda environment: next(connections))
    assert silver.transform("test") == 1
    assert first.events[-2:] == [("commit",), ("close",)]
    assert second.events[-2:] == [("rollback",), ("close",)]
    assert any(event[0] == "execute" and event[1] == "fictional reviewed SQL" for event in first.events)
    assert any(event[0] == "execute" and event[1] == "fictional reviewed SQL" for event in second.events)


def test_uncertain_commit_is_not_retried_or_disclosed(monkeypatch):
    """A lost acknowledgement stops processing rather than replaying blindly."""
    connection = FakeConnection("f0000000-0000-4000-8000-000000000001", commit_fails=True)
    connect = Mock(return_value=connection)
    monkeypatch.setattr(silver, "_load_transform", lambda: "fictional reviewed SQL")
    monkeypatch.setattr(silver, "connect_database", connect)
    with pytest.raises(silver.SilverTransformError) as failure:
        silver.transform("test")
    assert "unresolved" in str(failure.value).lower()
    assert "fictional-sensitive-driver-detail" not in str(failure.value)
    assert connect.call_count == 1
    assert connection.events[-2:] == [("rollback",), ("close",)]


def test_transform_failure_stops_before_later_runs_and_hides_details(monkeypatch):
    """A pre-commit SQL failure rolls back, closes, and never selects another run."""
    class FailingConnection(FakeConnection):
        """Record the SQL attempt, then raise a fictional sensitive error."""

        def execute(self, sql, parameters=None):
            """Fail only on the reviewed transformation, not on its setup queries."""
            if sql == "fictional reviewed SQL":
                self.events.append(("execute", sql, parameters))
                raise RuntimeError("fictional-sensitive-private-detail")
            return super().execute(sql, parameters)

    connection = FailingConnection("f0000000-0000-4000-8000-000000000001")
    connect = Mock(return_value=connection)
    monkeypatch.setattr(silver, "_load_transform", lambda: "fictional reviewed SQL")
    monkeypatch.setattr(silver, "connect_database", connect)
    with pytest.raises(silver.SilverTransformError) as failure:
        silver.transform("test")
    assert "fictional-sensitive-private-detail" not in str(failure.value)
    assert connect.call_count == 1
    assert ("commit",) not in connection.events
    assert connection.events[-2:] == [("rollback",), ("close",)]
