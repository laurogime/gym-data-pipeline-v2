-- Administrator entry point: definitions and permissions commit together.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
\ir 003_silver_schema.sql

DO $silver_permissions$
DECLARE
    owner_role text;
    runtime_role text;
    table_name text;
    is_current boolean;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Silver permissions require the postgres administrator.';
    END IF;
    CASE current_database()
        WHEN 'gym_v2_dev' THEN owner_role := 'gym_v2_dev_owner'; runtime_role := 'gym_v2_dev_runtime';
        WHEN 'gym_v2_test' THEN owner_role := 'gym_v2_test_owner'; runtime_role := 'gym_v2_test_runtime';
        ELSE RAISE EXCEPTION 'Silver permissions rejected an unsupported database.';
    END CASE;
    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    EXECUTE format('GRANT USAGE ON SCHEMA silver TO %I', runtime_role);
    EXECUTE format('GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA silver TO %I', runtime_role);
    EXECUTE format('GRANT UPDATE ON silver.exercises, silver.workout_sessions, silver.exercise_entries TO %I', runtime_role);

    -- Check effective permissions as well as direct ACLs, since membership
    -- could otherwise give a restricted role access to destructive operations.
    IF NOT has_schema_privilege(runtime_role, 'silver', 'USAGE')
       OR has_schema_privilege(runtime_role, 'silver', 'CREATE')
       OR (SELECT count(*) FROM pg_roles WHERE rolname IN ('gym_v2_dev_owner', 'gym_v2_test_owner')) <> 2
       OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('gym_v2_dev_owner', 'gym_v2_test_owner')
                  AND pg_has_role(runtime_role, oid, 'MEMBER')) THEN
        RAISE EXCEPTION 'Silver runtime schema permissions are incompatible.';
    END IF;
    FOREACH table_name IN ARRAY ARRAY['exercises','workout_sessions','exercise_entries',
        'measurement_versions','relationship_history','validation_issues','processed_runs'] LOOP
        is_current := table_name = ANY(ARRAY['exercises','workout_sessions','exercise_entries']);
        IF NOT has_table_privilege(runtime_role, 'silver.' || table_name, 'SELECT')
           OR NOT has_table_privilege(runtime_role, 'silver.' || table_name, 'INSERT')
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'UPDATE') IS DISTINCT FROM is_current
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'DELETE')
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'TRUNCATE')
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'REFERENCES')
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'TRIGGER')
           OR has_table_privilege(runtime_role, 'silver.' || table_name, 'MAINTAIN') THEN
            RAISE EXCEPTION 'Silver runtime table permissions are incompatible.';
        END IF;
    END LOOP;
    RESET ROLE;
END;
$silver_permissions$;
COMMIT;