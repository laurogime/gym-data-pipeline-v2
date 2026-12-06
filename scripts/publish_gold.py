"""Publish reporting tables from a verified Silver snapshot without contacting Notion."""

import argparse
from pathlib import Path

from scripts.database import connect_database


class GoldPublicationError(RuntimeError):
    """A sanitized publication failure without database or source details."""


def _load_sql(name: str) -> str:
    """Read a reviewed SQL script or fail without exposing local paths."""
    try:
        return (Path(__file__).resolve().parent.parent / "sql" / name).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise GoldPublicationError("A required publication script could not be loaded.") from None


def _rollback(connection) -> None:
    """Roll back if possible without replacing the original sanitized error."""
    if connection is not None:
        try:
            connection.rollback()
        except Exception:
            pass


def _release_and_close(connection, lock_acquired: bool) -> None:
    """Best-effort unlock and close; closing also releases a session lock."""
    if connection is None:
        return
    if lock_acquired:
        try:
            connection.execute("SELECT pg_catalog.pg_advisory_unlock(%s, %s)", (717028, 20))
        except Exception:
            pass
    try:
        connection.close()
    except Exception:
        pass


def publish(environment: str, *, allow_live_processing: bool = False) -> bool:
    """Publish one snapshot, returning True for a rebuild and False for a no-op.

    Only approved environments are accepted, and development needs explicit
    authorization. A session lock is obtained before the repeatable-read
    snapshot; errors roll back, and an uncertain commit requires investigation.
    Database and SQL details never escape in the raised GoldPublicationError.
    """
    if not isinstance(environment, str) or environment not in ("dev", "test"):
        raise GoldPublicationError("Choose an explicit supported database environment.")
    if environment == "dev" and allow_live_processing is not True:
        raise GoldPublicationError("Development publication requires explicit authorization.")
    audit_sql = _load_sql("005_silver_transform.sql")
    publish_sql = _load_sql("008_gold_publish.sql")
    connection = None
    lock_acquired = False
    committing = False
    try:
        connection = connect_database(environment, role="gold")
        # A session lock survives this preliminary commit. Acquiring it before
        # the snapshot prevents waiting for Silver with an already stale view.
        connection.execute("SET LOCAL lock_timeout = '5s'")
        connection.execute("SET LOCAL statement_timeout = '5min'")
        lock_acquired = connection.execute(
            "SELECT pg_catalog.pg_try_advisory_lock(%s, %s)", (717028, 20)
        ).fetchone() == (True,)
        if not lock_acquired:
            raise GoldPublicationError("Another Silver or Gold processor is active.")
        connection.commit()

        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        connection.execute("SET LOCAL lock_timeout = '5s'")
        connection.execute("SET LOCAL statement_timeout = '5min'")
        # Reject absent or pending source history before inspecting Bronze
        # payloads; later checks run against this same repeatable-read snapshot.
        preflight = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM silver.processed_runs), "
            "EXISTS (SELECT 1 FROM bronze.ingestion_runs b "
            "LEFT JOIN silver.processed_runs p ON p.run_id = b.run_id "
            "WHERE p.run_id IS NULL)"
        ).fetchone()
        if preflight != (True, False):
            raise GoldPublicationError("Upstream processing is incomplete.")
        # Empty is the existing audit-only mode; the Gold role cannot write
        # upstream even if a future change accidentally selects a run.
        connection.execute("SELECT pg_catalog.set_config(%s, %s, true)",
                           ("gym_v2.silver_run_id", ""))
        connection.execute(audit_sql)
        connection.execute(publish_sql)
        result = connection.execute(
            "SELECT pg_catalog.current_setting('gym_v2.gold_rebuilt', true)"
        ).fetchone()
        if result not in (("true",), ("false",)):
            raise GoldPublicationError("Publication verification did not complete.")
        if result == ("false",):
            _rollback(connection)
            return False
        committing = True
        connection.commit()
        committing = False
        return True
    except GoldPublicationError:
        _rollback(connection)
        if committing:
            raise GoldPublicationError(
                "The publication commit outcome is unresolved; stop and investigate."
            ) from None
        raise
    except Exception:
        _rollback(connection)
        if committing:
            raise GoldPublicationError(
                "The publication commit outcome is unresolved; stop and investigate."
            ) from None
        raise GoldPublicationError("Gold publication failed; investigate before retrying.") from None
    finally:
        _release_and_close(connection, lock_acquired)


class _SafeParser(argparse.ArgumentParser):
    """Reject bad CLI arguments without echoing arbitrary supplied values."""

    def error(self, message):
        """Exit with a fixed message rather than displaying untrusted arguments."""
        self.exit(2, "Invalid arguments. Choose an environment and required authorization.\n")


def main(argv=None) -> int:
    """Run the publisher and return zero on success or one on a safe failure."""
    parser = _SafeParser(description="Publish reviewed Gold reporting data.")
    parser.add_argument("--environment", required=True, choices=("dev", "test"))
    parser.add_argument("--allow-live-processing", action="store_true")
    args = parser.parse_args(argv)
    try:
        rebuilt = publish(args.environment, allow_live_processing=args.allow_live_processing)
    except GoldPublicationError as error:
        print(str(error))
        return 1
    print("Gold publication completed." if rebuilt else "Gold publication is unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
