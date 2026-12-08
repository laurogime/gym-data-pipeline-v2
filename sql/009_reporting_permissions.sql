-- Run with psql as postgres on the approved local development or test database.
-- Passwords are configured separately by the owner; none are stored here.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $reporting_prerequisites$
DECLARE
    object_name text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres'
       OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)
       OR current_setting('server_version_num')::integer / 10000 <> 18
       OR inet_server_addr() IS NULL
       OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
       OR inet_server_port() IS DISTINCT FROM 5432
       OR current_database() NOT IN ('gym_v2_dev', 'gym_v2_test')
       OR NOT EXISTS (
           SELECT 1 FROM pg_database
           WHERE datname = current_database() AND pg_get_userbyid(datdba) = 'postgres'
             AND pg_encoding_to_char(encoding) = 'UTF8'
       ) THEN
        RAISE EXCEPTION 'Reporting setup requires the approved administrator, database, and local PostgreSQL 18 endpoint.';
    END IF;

    -- Never let the existing schema validators create or upgrade application
    -- objects as a side effect: a complete M1 installation is a prerequisite.
    FOREACH object_name IN ARRAY ARRAY[
        'bronze.ingestion_runs', 'bronze.source_records',
        'silver.exercises', 'silver.workout_sessions', 'silver.exercise_entries',
        'silver.measurement_versions', 'silver.relationship_history',
        'silver.validation_issues', 'silver.processed_runs',
        'gold.exercise_progression', 'gold.workout_duration',
        'gold.publication_state', 'gold.daily_exercise_progression'
    ] LOOP
        IF to_regclass(object_name) IS NULL THEN
            RAISE EXCEPTION 'Reporting setup requires the complete M1 installation.';
        END IF;
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = to_regclass('bronze.ingestion_runs')
          AND attname = 'source_manifest' AND attnum > 0 AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION 'Reporting setup requires the upgraded Bronze installation.';
    END IF;

    -- Hold existing relations stable between the preflight and final checks.
    LOCK TABLE bronze.ingestion_runs, bronze.source_records,
        silver.exercises, silver.workout_sessions, silver.exercise_entries,
        silver.measurement_versions, silver.relationship_history,
        silver.validation_issues, silver.processed_runs,
        gold.exercise_progression, gold.workout_duration, gold.publication_state,
        gold.daily_exercise_progression IN ACCESS SHARE MODE;
END;
$reporting_prerequisites$;

-- These validators check the full definitions, ownership and current ACLs.
-- Their short-lived reference schemas do not alter application objects.
\ir 001_bronze_schema.sql
\ir 003_silver_schema.sql
\ir 006_gold_schema.sql

DO $reporting_permissions$
DECLARE
    reporting_role text;
    owner_role text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    CASE current_database()
        WHEN 'gym_v2_dev' THEN
            reporting_role := 'gym_v2_dev_reporting'; owner_role := 'gym_v2_dev_owner';
        WHEN 'gym_v2_test' THEN
            reporting_role := 'gym_v2_test_reporting'; owner_role := 'gym_v2_test_owner';
        ELSE RAISE EXCEPTION 'Reporting setup rejected an unsupported database.';
    END CASE;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = reporting_role) THEN
        EXECUTE format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', reporting_role);
    END IF;
    -- postgres owns the database; the application owner owns the Gold objects.
    -- Explicit grants retain the expected grantor and never grant base-table access.
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), reporting_role);
    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    EXECUTE format('GRANT USAGE ON SCHEMA gold TO %I', reporting_role);
    EXECUTE format('GRANT SELECT ON gold.daily_exercise_progression, gold.workout_duration, gold.publication_state TO %I', reporting_role);
    RESET ROLE;
END;
$reporting_permissions$;

-- Reject incomplete or excessive permissions before committing the transaction.
\ir 001_bronze_schema.sql
\ir 003_silver_schema.sql
\ir 006_gold_schema.sql
COMMIT;