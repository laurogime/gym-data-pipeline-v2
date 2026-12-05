"""Run the reviewed Silver transformation without contacting Notion."""

import argparse
from pathlib import Path

from scripts.database import connect_database


class SilverTransformError(RuntimeError):
    """A sanitized failure that does not include source values or driver details."""


def _close(connection):
    """Close a connection without exposing a secondary driver error."""
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass


def _rollback(connection):
    """Discard an unfinished transaction without exposing a secondary error."""
    if connection is not None:
        try:
            connection.rollback()
        except Exception:
            pass


def _load_transform():
    """Read the reviewed local SQL; report a safe operational failure if unavailable."""
    path = Path(__file__).resolve().parent.parent / "sql" / "005_silver_transform.sql"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise SilverTransformError("The Silver transformation could not be loaded.") from None


def transform(environment: str, *, allow_live_processing: bool = False) -> int:
    """Transform pending runs in order and return their count, or raise a safe error.

    Each run uses a fresh verified connection and one repeatable-read transaction.
    A final no-op transaction audits previously processed Bronze runs. Development
    processing needs explicit authorization. A failed or uncertain commit stops the
    entire invocation; no automatic replay is attempted.
    """
    if environment not in ("dev", "test"):
        raise SilverTransformError("Choose an explicit supported database environment.")
    if environment == "dev" and allow_live_processing is not True:
        raise SilverTransformError("Development processing requires explicit authorization.")
    sql = _load_transform()
    processed = 0
    while True:
        connection = None
        committing = False
        try:
            connection = connect_database(environment)
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute("SET LOCAL statement_timeout = '5min'")
            # Never wait with a stale snapshot for another Silver processor.
            acquired = connection.execute(
                "SELECT pg_catalog.pg_try_advisory_xact_lock(%s, %s)",
                (717028, 20),
            ).fetchone()
            if acquired != (True,):
                raise SilverTransformError("Another Silver processor is active; try again later.")
            row = connection.execute(
                "SELECT b.run_id FROM bronze.ingestion_runs AS b "
                "LEFT JOIN silver.processed_runs AS p ON p.run_id = b.run_id "
                "WHERE p.run_id IS NULL "
                "ORDER BY b.extraction_completed_at, b.started_at, b.run_id LIMIT 1"
            ).fetchone()
            run_id = str(row[0]) if row is not None else ""
            # Bind the UUID rather than interpolating it into the SQL script. An
            # empty value asks SQL to audit processed history without applying a run.
            connection.execute("SELECT pg_catalog.set_config(%s, %s, true)",
                               ("gym_v2.silver_run_id", run_id))
            connection.execute(sql)
            if row is None:
                connection.rollback()
                return processed
            committing = True
            connection.commit()
            committing = False
            processed += 1
        except Exception:
            _rollback(connection)
            if committing:
                # The server may have committed despite a lost acknowledgement.
                # Do not retry or print the driver exception or run identifier.
                raise SilverTransformError(
                    "A Silver commit outcome is unresolved; stop and investigate."
                ) from None
            raise SilverTransformError("Silver processing failed; no later runs were processed.") from None
        finally:
            _close(connection)


class _SafeParser(argparse.ArgumentParser):
    """Reject invalid arguments without echoing arbitrary user-supplied values."""

    def error(self, message):
        """Stop with a fixed error; argument contents may be private."""
        self.exit(2, "Invalid arguments. Choose an environment and any required authorization.\n")


def main(argv=None) -> int:
    """Run the CLI and return zero for success or one for a sanitized failure."""
    parser = _SafeParser(description="Transform committed Bronze runs into Silver.")
    parser.add_argument("--environment", required=True, choices=("dev", "test"))
    parser.add_argument("--allow-live-processing", action="store_true")
    args = parser.parse_args(argv)
    try:
        count = transform(args.environment, allow_live_processing=args.allow_live_processing)
    except SilverTransformError as error:
        print(str(error))
        return 1
    print(f"Silver processing completed: {count} run(s) processed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
