"""Offline tests for the Gold controller's authorization and safe failures."""

from unittest.mock import Mock

import pytest

from scripts import publish_gold as gold


@pytest.mark.parametrize("environment", ["", "production", None, 1])
def test_invalid_environment_never_connects(monkeypatch, environment):
    """Unsupported environments cannot direct publication to another database."""
    connect = Mock()
    monkeypatch.setattr(gold, "connect_database", connect)
    with pytest.raises(gold.GoldPublicationError):
        gold.publish(environment)
    connect.assert_not_called()


def test_development_requires_explicit_authorization(monkeypatch):
    """Development authorization must be checked before opening a connection."""
    connect = Mock()
    monkeypatch.setattr(gold, "connect_database", connect)
    with pytest.raises(gold.GoldPublicationError):
        gold.publish("dev")
    connect.assert_not_called()


def test_cli_rejects_unauthorized_development(monkeypatch, capsys):
    """The command line must enforce the same development boundary."""
    connect = Mock()
    monkeypatch.setattr(gold, "connect_database", connect)
    assert gold.main(["--environment", "dev"]) != 0
    connect.assert_not_called()
    assert "authorization" in (capsys.readouterr().out).lower()


def test_cli_does_not_disclose_operational_exception(monkeypatch, capsys):
    """A fictional driver detail must not be printed on publication failure."""
    sentinel = "fictional-sensitive-driver-detail"

    def reject(*args, **kwargs):
        """Simulate an unexpected connection failure containing sensitive text."""
        raise RuntimeError(sentinel)

    monkeypatch.setattr(gold, "connect_database", reject)
    assert gold.main(["--environment", "test"]) != 0
    captured = capsys.readouterr()
    assert sentinel not in captured.out + captured.err

class FakeResult:
    """Return synthetic single rows without simulating database behavior."""

    def __init__(self, row):
        self.row = row

    def fetchone(self):
        """Return the preselected scalar result for one controller query."""
        return self.row


class FakeConnection:
    """Record controller calls to test ordering and safe failure paths offline."""

    def __init__(self, *, fail_commit=False, fail_sql=False):
        self.events = []
        self.commits = 0
        self.fail_commit = fail_commit
        self.fail_sql = fail_sql

    def execute(self, query, params=None):
        """Record SQL and supply only the independently specified control results."""
        self.events.append(("execute", query, params))
        if "pg_try_advisory_lock" in query:
            return FakeResult((True,))
        if "SELECT EXISTS" in query.upper():
            return FakeResult((True, False))
        if "current_setting('gym_v2.gold_rebuilt'" in query:
            return FakeResult(("true",))
        if query == "fictional publication SQL" and self.fail_sql:
            raise RuntimeError("fictional-sensitive-failure")
        return FakeResult(None)

    def commit(self):
        """Simulate losing only the publication commit acknowledgement."""
        self.events.append(("commit",))
        self.commits += 1
        if self.commits == 2 and self.fail_commit:
            raise RuntimeError("fictional-sensitive-failure")

    def rollback(self):
        """Record a rollback request."""
        self.events.append(("rollback",))

    def close(self):
        """Record connection closure."""
        self.events.append(("close",))


def fake_publisher(monkeypatch, connection):
    """Replace SQL files and the connection with deterministic synthetic objects."""
    monkeypatch.setattr(gold, "_load_sql", lambda name: "fictional audit SQL" if name.startswith("005")
                        else "fictional publication SQL")
    connect = Mock(return_value=connection)
    monkeypatch.setattr(gold, "connect_database", connect)
    return connect


def test_lock_precedes_snapshot_and_release_follows_commit(monkeypatch):
    """G17: the session lock survives its preliminary transaction before the snapshot."""
    connection = FakeConnection()
    connect = fake_publisher(monkeypatch, connection)
    assert gold.publish("test") is True
    connect.assert_called_once_with("test", role="gold")
    sql = [event[1] for event in connection.events if event[0] == "execute"]
    lock = next(i for i, value in enumerate(sql) if "pg_try_advisory_lock" in value)
    snapshot = next(i for i, value in enumerate(sql) if "REPEATABLE READ" in value)
    audit = sql.index("fictional audit SQL")
    publish = sql.index("fictional publication SQL")
    unlock = next(i for i, value in enumerate(sql) if "pg_advisory_unlock" in value)
    assert lock < snapshot < audit < publish < unlock
    events = connection.events
    lock_event = next(i for i, event in enumerate(events) if event[0] == "execute" and "pg_try_advisory_lock" in event[1])
    snapshot_event = next(i for i, event in enumerate(events) if event[0] == "execute" and "REPEATABLE READ" in event[1])
    assert ("commit",) in events[lock_event:snapshot_event]
    assert connection.commits == 2
    assert events[-1] == ("close",)


@pytest.mark.parametrize("failure", ["sql", "commit"])
def test_failure_rolls_back_and_releases_lock_without_disclosure(monkeypatch, failure):
    """A SQL error or uncertain commit stops and closes without a blind retry."""
    connection = FakeConnection(fail_sql=failure == "sql", fail_commit=failure == "commit")
    connect = fake_publisher(monkeypatch, connection)
    with pytest.raises(gold.GoldPublicationError) as caught:
        gold.publish("test")
    assert "fictional-sensitive-failure" not in str(caught.value)
    if failure == "commit":
        assert "unresolved" in str(caught.value).lower()
    assert connect.call_count == 1
    assert ("rollback",) in connection.events
    assert any(event[0] == "execute" and "pg_advisory_unlock" in event[1] for event in connection.events)
    assert connection.events[-1] == ("close",)
