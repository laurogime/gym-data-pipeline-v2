"""Explicit, local runtime connections; importing this module performs no I/O."""

import os
from pathlib import Path

import psycopg


class DatabaseConnectionError(RuntimeError):
    """A safe connection failure without driver details or credential locations."""


def connect_database(environment: str, *, role: str = "pipeline") -> psycopg.Connection:
    """Return an idle transactional pipeline or Gold connection for dev or test.

    Require an absolute PGPASSFILE path and reject other PG-prefixed settings.
    Libpq, not Python, reads the password file. Verify database, session identity,
    and effective identity before returning; close on failure and expose only a
    fixed DatabaseConnectionError. The caller owns commit/rollback and closing.
    ``role`` must be exactly ``pipeline`` or ``gold``; it cannot select an owner.
    No retries, pooling, administrator connections, or data writes occur here.
    """
    environments = {
        "dev": ("gym_v2_dev", "gym_v2_dev_runtime"),
        "test": ("gym_v2_test", "gym_v2_test_runtime"),
    }
    if not isinstance(environment, str) or environment not in environments:
        raise DatabaseConnectionError("Choose an explicit supported database environment.")
    if not isinstance(role, str) or role not in ("pipeline", "gold"):
        raise DatabaseConnectionError("Choose a supported runtime connection role.")

    # Reject overrides rather than editing process-wide settings or allowing a
    # service file, password variable, host address, or options to change intent.
    if any(key.upper().startswith("PG") and key.upper() != "PGPASSFILE" for key in os.environ):
        raise DatabaseConnectionError("Conflicting PostgreSQL environment settings are not allowed.")
    passfile = os.environ.get("PGPASSFILE")
    if (not isinstance(passfile, str) or not passfile.strip()
            or "\x00" in passfile or not Path(passfile).is_absolute()):
        raise DatabaseConnectionError("Configure an absolute PostgreSQL password-file location.")

    database_name, runtime_role = environments[environment]
    if role == "gold":
        runtime_role = f"gym_v2_{environment}_gold_runtime"
    connection = None
    try:
        # Fix both hostname (password-file matching) and address (no DNS or
        # multi-host routing). Require SCRAM so trust authentication cannot mask
        # a missing password. Transport is loopback TCP, without TLS or GSS.
        connection = psycopg.connect(
            host="localhost", hostaddr="127.0.0.1", port=5432,
            dbname=database_name, user=runtime_role, passfile=passfile,
            require_auth="scram-sha-256", sslmode="disable", gssencmode="disable",
            connect_timeout=5, options="-c search_path=pg_catalog",
            application_name="gym_data_pipeline_v2", client_encoding="UTF8",
            autocommit=False,
        )
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_catalog.current_database(), session_user, current_user")
            identity = cursor.fetchone()
        if identity != (database_name, runtime_role, runtime_role):
            raise DatabaseConnectionError("Database connection identity verification failed.")
        # Even a SELECT starts a transaction. Return idle so the caller controls
        # the first application transaction instead of inheriting our probe.
        connection.rollback()
        return connection
    except Exception:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                # A cleanup error must not reveal details or replace safe failure.
                pass
        raise DatabaseConnectionError("Database connection could not be verified.") from None
