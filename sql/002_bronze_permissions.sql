-- Owner-run entry point: definitions and grants succeed or roll back together.
-- \ir resolves relative to this file, not to the shell's starting directory.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
\ir 001_bronze_schema.sql

DO $bronze_permissions$
DECLARE
    owner_role text;
    runtime_role text;
    table_name text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres' THEN
        RAISE EXCEPTION 'Bronze permissions require the postgres administrator.';
    END IF;
    CASE current_database()
        WHEN 'gym_v2_dev' THEN
            owner_role := 'gym_v2_dev_owner';
            runtime_role := 'gym_v2_dev_runtime';
        WHEN 'gym_v2_test' THEN
            owner_role := 'gym_v2_test_owner';
            runtime_role := 'gym_v2_test_runtime';
        ELSE
            RAISE EXCEPTION 'Bronze permissions rejected an unsupported database.';
    END CASE;

    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    EXECUTE format('GRANT USAGE ON SCHEMA bronze TO %I', runtime_role);
    EXECUTE format('GRANT SELECT, INSERT ON TABLE bronze.ingestion_runs, bronze.source_records TO %I', runtime_role);

    -- Check effective privileges too: a membership must not bypass append-only
    -- access even if the object's direct ACL looks correct.
    IF NOT has_schema_privilege(runtime_role, 'bronze', 'USAGE')
       OR has_schema_privilege(runtime_role, 'bronze', 'CREATE')
       OR pg_has_role(runtime_role, owner_role, 'MEMBER') THEN
        RAISE EXCEPTION 'Bronze runtime schema permissions are incompatible.';
    END IF;
    FOREACH table_name IN ARRAY ARRAY['bronze.ingestion_runs', 'bronze.source_records'] LOOP
        IF NOT has_table_privilege(runtime_role, table_name, 'SELECT')
           OR NOT has_table_privilege(runtime_role, table_name, 'INSERT')
           OR has_table_privilege(runtime_role, table_name, 'UPDATE')
           OR has_table_privilege(runtime_role, table_name, 'DELETE')
           OR has_table_privilege(runtime_role, table_name, 'TRUNCATE')
           OR has_table_privilege(runtime_role, table_name, 'REFERENCES')
           OR has_table_privilege(runtime_role, table_name, 'TRIGGER')
           OR has_table_privilege(runtime_role, table_name, 'MAINTAIN') THEN
            RAISE EXCEPTION 'Bronze runtime table permissions are incompatible.';
        END IF;
    END LOOP;
    RESET ROLE;
END;
$bronze_permissions$;
COMMIT;
