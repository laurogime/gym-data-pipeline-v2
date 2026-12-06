-- Owner-run entry point: existing definitions, new definitions and grants
-- are checked and committed together, or every change is rolled back.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $gold_prerequisites$
DECLARE
    owner_role text;
    gold_role text;
    other_database text;
    gold_id oid;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres'
       OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)
       OR current_setting('server_version_num')::integer / 10000 <> 18
       OR inet_server_addr() IS NULL
       OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
       OR inet_server_port() IS DISTINCT FROM 5432 THEN
        RAISE EXCEPTION 'Gold setup requires the approved administrator and endpoint.';
    END IF;
    CASE current_database()
        WHEN 'gym_v2_dev' THEN
            owner_role := 'gym_v2_dev_owner'; gold_role := 'gym_v2_dev_gold_runtime'; other_database := 'gym_v2_test';
        WHEN 'gym_v2_test' THEN
            owner_role := 'gym_v2_test_owner'; gold_role := 'gym_v2_test_gold_runtime'; other_database := 'gym_v2_dev';
        ELSE RAISE EXCEPTION 'Gold setup rejected an unsupported database.';
    END CASE;
    SELECT oid INTO gold_id FROM pg_roles WHERE rolname = gold_role AND rolcanlogin
        AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF gold_id IS NULL OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = gold_id OR roleid = gold_id)
       OR NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = other_database)
       OR NOT has_database_privilege(gold_id, current_database(), 'CONNECT')
       -- A runtime role may connect to its database but may not delegate access.
       OR has_database_privilege(gold_id, current_database(), 'CONNECT WITH GRANT OPTION')
       OR has_database_privilege(gold_id, other_database, 'CONNECT')
       OR has_database_privilege(gold_id, current_database(), 'CREATE')
       OR has_database_privilege(gold_id, current_database(), 'TEMPORARY')
       OR has_database_privilege(gold_id, other_database, 'CREATE')
       OR has_database_privilege(gold_id, other_database, 'TEMPORARY')
       OR NOT EXISTS (SELECT 1 FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner
                      WHERE n.nspname = 'bronze' AND r.rolname = owner_role)
       OR NOT EXISTS (SELECT 1 FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner
                      WHERE n.nspname = 'silver' AND r.rolname = owner_role)
       -- Gold setup must inspect an upgraded Bronze installation, never
       -- invoke the legacy manifest migration as a side effect.
       OR NOT EXISTS (
           SELECT 1 FROM pg_attribute a
           WHERE a.attrelid = to_regclass('bronze.ingestion_runs')
             AND a.attname = 'source_manifest' AND a.attnum > 0 AND NOT a.attisdropped
       ) THEN
        RAISE EXCEPTION 'Gold setup requires the approved upstream schemas and restricted role.';
    END IF;
END;
$gold_prerequisites$;

-- These exact validators reject partial pre-existing grants before installation.
\ir 001_bronze_schema.sql
\ir 003_silver_schema.sql
\ir 006_gold_schema.sql

DO $gold_permissions$
DECLARE
    owner_role text;
    gold_role text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    CASE current_database()
        WHEN 'gym_v2_dev' THEN owner_role := 'gym_v2_dev_owner'; gold_role := 'gym_v2_dev_gold_runtime';
        WHEN 'gym_v2_test' THEN owner_role := 'gym_v2_test_owner'; gold_role := 'gym_v2_test_gold_runtime';
        ELSE RAISE EXCEPTION 'Gold setup rejected an unsupported database.';
    END CASE;
    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    EXECUTE format('GRANT USAGE ON SCHEMA bronze, silver, gold TO %I', gold_role);
    EXECUTE format('GRANT SELECT ON bronze.ingestion_runs, bronze.source_records TO %I', gold_role);
    EXECUTE format('GRANT SELECT ON silver.exercises, silver.workout_sessions, silver.exercise_entries, silver.measurement_versions, silver.processed_runs TO %I', gold_role);
    EXECUTE format('GRANT SELECT, INSERT, DELETE ON gold.exercise_progression, gold.workout_duration TO %I', gold_role);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE ON gold.publication_state TO %I', gold_role);
    EXECUTE format('GRANT SELECT ON gold.daily_exercise_progression TO %I', gold_role);
    RESET ROLE;
END;
$gold_permissions$;

-- Recheck the complete final state before committing any grant or object.
\ir 001_bronze_schema.sql
\ir 003_silver_schema.sql
\ir 006_gold_schema.sql
COMMIT;
