-- Included by 004 so setup and grants commit atomically.
\set ON_ERROR_STOP on

DO $silver_schema$
DECLARE
    owner_role text;
    runtime_role text;
    other_database text;
    reporting_id oid;
    other_reporting_id oid;
    other_reporting_database text;
    reporting_installed boolean;
    owner_id oid;
    runtime_id oid;
    gold_id oid;
    gold_installed boolean;
    scratch_schema text := 'silver_setup_check_' || pg_backend_pid()::text;
    schema_missing boolean;
    target_schema text;
BEGIN
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres'
       OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = session_user)
       OR current_setting('server_version_num')::integer / 10000 <> 18
       OR inet_server_addr() IS NULL
       OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
       OR inet_server_port() IS DISTINCT FROM 5432 THEN
        RAISE EXCEPTION 'Silver setup requires the approved administrator and loopback PostgreSQL 18 endpoint.';
    END IF;
    CASE current_database()
        WHEN 'gym_v2_dev' THEN
            owner_role := 'gym_v2_dev_owner'; runtime_role := 'gym_v2_dev_runtime'; other_database := 'gym_v2_test';
        WHEN 'gym_v2_test' THEN
            owner_role := 'gym_v2_test_owner'; runtime_role := 'gym_v2_test_runtime'; other_database := 'gym_v2_dev';
        ELSE RAISE EXCEPTION 'Silver setup rejected an unsupported database.';
    END CASE;
    SELECT oid INTO owner_id FROM pg_roles WHERE rolname = owner_role
      AND NOT (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    SELECT oid INTO runtime_id FROM pg_roles WHERE rolname = runtime_role AND rolcanlogin
      AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF owner_id IS NULL OR runtime_id IS NULL
       OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = owner_id OR roleid = owner_id)
       OR (SELECT count(*) FROM pg_roles WHERE rolname IN ('gym_v2_dev_owner', 'gym_v2_test_owner')) <> 2
       OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN ('gym_v2_dev_owner', 'gym_v2_test_owner')
                  AND pg_has_role(runtime_id, oid, 'MEMBER'))
       OR NOT has_database_privilege(runtime_id, current_database(), 'CONNECT')
       OR has_database_privilege(runtime_id, other_database, 'CONNECT')
       OR has_database_privilege(runtime_id, current_database(), 'CREATE')
       OR has_database_privilege(runtime_id, current_database(), 'TEMPORARY')
       OR has_database_privilege(owner_id, current_database(), 'CREATE')
       OR NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = current_database()
                      AND pg_get_userbyid(datdba) = 'postgres' AND pg_encoding_to_char(encoding) = 'UTF8')
       OR EXISTS (SELECT 1 FROM pg_database d,
                  LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
                  WHERE d.datname IN (current_database(), other_database) AND a.grantee = 0)
       OR NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'bronze' AND nspowner = owner_id)
       OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = to_regclass('bronze.ingestion_runs') AND relowner = owner_id)
       OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = to_regclass('bronze.source_records') AND relowner = owner_id)
       OR EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclrole = owner_id AND defaclnamespace = 0) THEN
        RAISE EXCEPTION 'Silver setup requires the approved Bronze owner and restricted database roles.';
    END IF;

    -- A role with no local grants is unconfigured; a completely revoked former
    -- installation is indistinguishable. Any grant requires the full contract.
    other_reporting_database := CASE current_database() WHEN 'gym_v2_dev' THEN 'gym_v2_test' ELSE 'gym_v2_dev' END;
    SELECT oid INTO reporting_id FROM pg_roles WHERE rolname = CASE current_database()
        WHEN 'gym_v2_dev' THEN 'gym_v2_dev_reporting' ELSE 'gym_v2_test_reporting' END;
    SELECT oid INTO other_reporting_id FROM pg_roles WHERE rolname = CASE current_database()
        WHEN 'gym_v2_dev' THEN 'gym_v2_test_reporting' ELSE 'gym_v2_dev_reporting' END;
    IF EXISTS (
        SELECT 1 FROM pg_roles r WHERE r.oid IN (reporting_id, other_reporting_id)
          AND (NOT r.rolcanlogin OR r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls
               OR r.rolconnlimit = 0 OR (r.rolvaliduntil IS NOT NULL AND r.rolvaliduntil <= CURRENT_TIMESTAMP))
    ) OR EXISTS (
        SELECT 1 FROM pg_auth_members WHERE member IN (reporting_id, other_reporting_id)
           OR roleid IN (reporting_id, other_reporting_id)
    ) OR EXISTS (
        SELECT 1 FROM pg_shdepend WHERE refclassid = 'pg_authid'::regclass
          AND refobjid IN (reporting_id, other_reporting_id) AND deptype = 'o'
    ) OR EXISTS (
        SELECT 1 FROM pg_database d, LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
        WHERE d.datname IN (current_database(), other_reporting_database) AND a.grantee = 0
    ) OR EXISTS (
        SELECT 1 FROM pg_default_acl d LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace,
          LATERAL aclexplode(d.defaclacl) a
        WHERE (d.defaclnamespace = 0 OR (n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'))
          AND a.grantee IN (0, reporting_id, other_reporting_id)
    ) THEN
        RAISE EXCEPTION 'Reporting roles or managed database privileges are incompatible.';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM pg_database d, LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
        WHERE d.datname = current_database() AND a.grantee = reporting_id
        UNION ALL
        SELECT 1 FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND a.grantee = reporting_id
        UNION ALL
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
          LATERAL aclexplode(coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND c.relkind IN ('r','p','v','m','f','S') AND a.grantee = reporting_id
        UNION ALL
        SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace, LATERAL aclexplode(a.attacl) x
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND x.grantee = reporting_id
    ) INTO reporting_installed;

    -- Exact direct ACLs retain grantors and grant options and reject partial
    -- installations, opposite-environment grants, and extra application objects.
    IF EXISTS (
        WITH expected(grantee, grantor, privilege_type, is_grantable) AS (
            SELECT reporting_id, datdba, 'CONNECT'::text, false FROM pg_database
            WHERE datname = current_database() AND reporting_installed
        ), actual AS (
            SELECT a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_database d, LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
            WHERE d.datname = current_database() AND a.grantee IN (reporting_id, other_reporting_id)
        ) SELECT 1 FROM expected e FULL JOIN actual a USING (grantee, grantor, privilege_type, is_grantable)
          WHERE e.grantee IS NULL OR a.grantee IS NULL
    ) OR EXISTS (
        WITH expected(scope, object_name, grantee, grantor, privilege_type, is_grantable) AS (
            SELECT 'gold'::text, 'gold'::text, reporting_id, owner_id, 'USAGE'::text, false WHERE reporting_installed
            UNION ALL SELECT 'gold', t, reporting_id, owner_id, 'SELECT', false
              FROM unnest(ARRAY['daily_exercise_progression','workout_duration','publication_state']) t WHERE reporting_installed
        ), actual AS (
            SELECT n.nspname::text AS scope, n.nspname::text AS object_name,
                   a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND a.grantee IN (reporting_id, other_reporting_id)
            UNION ALL
            SELECT n.nspname::text, c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
              LATERAL aclexplode(coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              AND c.relkind IN ('r','p','v','m','f','S') AND a.grantee IN (reporting_id, other_reporting_id)
        ) SELECT 1 FROM expected e FULL JOIN actual a USING (scope, object_name, grantee, grantor, privilege_type, is_grantable)
          WHERE e.scope IS NULL OR a.scope IS NULL
    ) OR EXISTS (
        SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace, LATERAL aclexplode(a.attacl) x
        WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND x.grantee IN (0, reporting_id, other_reporting_id)
    ) OR EXISTS (
        -- Explicit routine/type grants are not part of the reporting contract.
        -- PUBLIC defaults remain available where PostgreSQL normally permits them.
        SELECT 1 FROM pg_proc p, LATERAL aclexplode(p.proacl) a
        WHERE a.grantee IN (reporting_id, other_reporting_id)
        UNION ALL
        SELECT 1 FROM pg_type t, LATERAL aclexplode(t.typacl) a
        WHERE a.grantee IN (reporting_id, other_reporting_id)
    ) THEN
        RAISE EXCEPTION 'Reporting grants are incomplete or incompatible.';
    END IF;

    -- Effective checks catch PUBLIC privileges and access outside the three
    -- managed schemas, including grants at individual-column granularity.
    IF (reporting_id IS NOT NULL AND (
           has_database_privilege(reporting_id, other_reporting_database, 'CONNECT,CREATE,TEMPORARY')
        OR has_database_privilege(reporting_id, current_database(), 'CREATE,TEMPORARY')
        OR has_database_privilege(reporting_id, current_database(), 'CONNECT WITH GRANT OPTION')
        OR (has_database_privilege(reporting_id, current_database(), 'CONNECT') IS DISTINCT FROM reporting_installed)
    )) OR (other_reporting_id IS NOT NULL AND has_database_privilege(other_reporting_id, current_database(), 'CONNECT,CREATE,TEMPORARY'))
    OR EXISTS (
        SELECT 1 FROM pg_namespace n CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id) AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND (has_schema_privilege(r.oid, n.oid, 'CREATE')
            OR has_schema_privilege(r.oid, n.oid, 'USAGE WITH GRANT OPTION')
            OR (n.nspname IN ('bronze','silver') AND has_schema_privilege(r.oid, n.oid, 'USAGE'))
            OR (n.nspname = 'gold' AND has_schema_privilege(r.oid, n.oid, 'USAGE')
                IS DISTINCT FROM (r.oid = reporting_id AND reporting_installed)))
    ) OR EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id) AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND c.relkind IN ('r','p','v','m','f') AND (
            has_table_privilege(r.oid, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,MAINTAIN')
            OR has_table_privilege(r.oid, c.oid, 'SELECT WITH GRANT OPTION')
            OR (has_table_privilege(r.oid, c.oid, 'SELECT') IS DISTINCT FROM
                (r.oid = reporting_id AND reporting_installed AND n.nspname = 'gold'
                 AND c.relname IN ('daily_exercise_progression','workout_duration','publication_state')))
            OR has_any_column_privilege(r.oid, c.oid, 'INSERT,UPDATE,REFERENCES')
            OR (has_any_column_privilege(r.oid, c.oid, 'SELECT') AND NOT
                (r.oid = reporting_id AND reporting_installed AND n.nspname = 'gold'
                 AND c.relname IN ('daily_exercise_progression','workout_duration','publication_state')))
          )
    ) OR EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id) AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND c.relkind = 'S' AND has_sequence_privilege(r.oid, c.oid, 'USAGE,SELECT,UPDATE')
    ) OR EXISTS (
        -- Grant options are forbidden even when a routine's schema is hidden;
        -- callable security-definer routines could bypass restricted tables.
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND (has_function_privilege(r.oid, p.oid, 'EXECUTE WITH GRANT OPTION')
            OR (p.prosecdef AND has_schema_privilege(r.oid, n.oid, 'USAGE')
                AND has_function_privilege(r.oid, p.oid, 'EXECUTE')))
    ) OR EXISTS (
        SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
          AND has_type_privilege(r.oid, t.oid, 'USAGE WITH GRANT OPTION')
    ) OR EXISTS (
        -- PostgreSQL also permits grant options on these non-table objects.
        SELECT 1 FROM pg_tablespace t CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND has_tablespace_privilege(r.oid, t.oid, 'CREATE WITH GRANT OPTION')
        UNION ALL
        SELECT 1 FROM pg_language l CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND has_language_privilege(r.oid, l.oid, 'USAGE WITH GRANT OPTION')
        UNION ALL
        SELECT 1 FROM pg_foreign_data_wrapper f CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND has_foreign_data_wrapper_privilege(r.oid, f.oid, 'USAGE WITH GRANT OPTION')
        UNION ALL
        SELECT 1 FROM pg_foreign_server s CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND has_server_privilege(r.oid, s.oid, 'USAGE WITH GRANT OPTION')
        UNION ALL
        -- Inspect large-object metadata only; never read large-object contents.
        SELECT 1 FROM pg_largeobject_metadata l CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND (has_largeobject_privilege(r.oid, l.oid, 'SELECT WITH GRANT OPTION')
               OR has_largeobject_privilege(r.oid, l.oid, 'UPDATE WITH GRANT OPTION'))
        UNION ALL
        SELECT 1 FROM pg_parameter_acl p CROSS JOIN pg_roles r
        WHERE r.oid IN (reporting_id, other_reporting_id)
          AND (has_parameter_privilege(r.oid, p.parname, 'SET WITH GRANT OPTION')
               OR has_parameter_privilege(r.oid, p.parname, 'ALTER SYSTEM WITH GRANT OPTION'))
    ) THEN
        RAISE EXCEPTION 'Effective reporting permissions are incompatible.';
    END IF;

    schema_missing := NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'silver');
    IF NOT schema_missing AND NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'silver' AND nspowner = owner_id) THEN
        RAISE EXCEPTION 'Existing Silver schema ownership is incompatible.';
    END IF;
    -- A separately created reference schema makes exact catalog comparisons
    -- possible without repairing or adopting any existing Silver object.
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = scratch_schema) THEN
        RAISE EXCEPTION 'Silver setup verification namespace is already in use.';
    END IF;
    -- The administrator creates owner-assigned schemas without granting the
    -- owner transient database CREATE privileges during definition checks.
    EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', scratch_schema, owner_role);
    IF schema_missing THEN
        EXECUTE format('CREATE SCHEMA silver AUTHORIZATION %I', owner_role);
    END IF;
    EXECUTE format('SET LOCAL ROLE %I', owner_role);

    FOREACH target_schema IN ARRAY CASE WHEN schema_missing THEN ARRAY[scratch_schema, 'silver'] ELSE ARRAY[scratch_schema] END LOOP
        EXECUTE format($ddl$
            CREATE TABLE %1$I.exercises (
                page_id uuid PRIMARY KEY, name text,
                archived boolean, is_archived boolean, in_trash boolean,
                is_missing boolean NOT NULL, last_seen_run_id uuid NOT NULL REFERENCES bronze.ingestion_runs(run_id),
                FOREIGN KEY (last_seen_run_id, page_id) REFERENCES bronze.source_records(run_id, page_id)
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.workout_sessions (
                page_id uuid PRIMARY KEY, name text, created_time timestamptz,
                archived boolean, is_archived boolean, in_trash boolean,
                is_missing boolean NOT NULL, last_seen_run_id uuid NOT NULL REFERENCES bronze.ingestion_runs(run_id),
                FOREIGN KEY (last_seen_run_id, page_id) REFERENCES bronze.source_records(run_id, page_id)
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.exercise_entries (
                page_id uuid PRIMARY KEY, created_time timestamptz, completed boolean,
                archived boolean, is_archived boolean, in_trash boolean,
                is_missing boolean NOT NULL, last_seen_run_id uuid NOT NULL REFERENCES bronze.ingestion_runs(run_id),
                accepted_exercise_id uuid REFERENCES %1$I.exercises(page_id),
                accepted_workout_session_id uuid REFERENCES %1$I.workout_sessions(page_id),
                exercise_status text NOT NULL CHECK (exercise_status IN ('valid', 'missing', 'multiple', 'unresolved', 'unavailable', 'malformed')),
                workout_status text NOT NULL CHECK (workout_status IN ('valid', 'missing', 'multiple', 'unresolved', 'unavailable', 'malformed')),
                reporting_eligible boolean NOT NULL,
                FOREIGN KEY (last_seen_run_id, page_id) REFERENCES bronze.source_records(run_id, page_id),
                CHECK (NOT reporting_eligible OR (NOT is_missing AND accepted_exercise_id IS NOT NULL
                    AND accepted_workout_session_id IS NOT NULL AND exercise_status = 'valid' AND workout_status = 'valid'))
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.measurement_versions (
                entry_id uuid NOT NULL REFERENCES %1$I.exercise_entries(page_id),
                version_number bigint NOT NULL CHECK (version_number > 0),
                run_id uuid NOT NULL,
                set_1_weight numeric, set_1_reps numeric,
                set_2_weight numeric, set_2_reps numeric,
                set_3_weight numeric, set_3_reps numeric, treadmill_km numeric,
                PRIMARY KEY (entry_id, version_number), UNIQUE (entry_id, run_id),
                FOREIGN KEY (run_id, entry_id) REFERENCES bronze.source_records(run_id, page_id),
                CHECK (set_1_weight IS NULL OR (set_1_weight >= 0 AND set_1_weight NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (set_2_weight IS NULL OR (set_2_weight >= 0 AND set_2_weight NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (set_3_weight IS NULL OR (set_3_weight >= 0 AND set_3_weight NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (treadmill_km IS NULL OR (treadmill_km >= 0 AND treadmill_km NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (set_1_reps IS NULL OR (set_1_reps > 0 AND set_1_reps = trunc(set_1_reps) AND set_1_reps NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (set_2_reps IS NULL OR (set_2_reps > 0 AND set_2_reps = trunc(set_2_reps) AND set_2_reps NOT IN ('Infinity'::numeric, 'NaN'::numeric))),
                CHECK (set_3_reps IS NULL OR (set_3_reps > 0 AND set_3_reps = trunc(set_3_reps) AND set_3_reps NOT IN ('Infinity'::numeric, 'NaN'::numeric)))
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.relationship_history (
                entry_id uuid NOT NULL REFERENCES %1$I.exercise_entries(page_id), run_id uuid NOT NULL,
                exercise_targets uuid[] NOT NULL, workout_targets uuid[] NOT NULL,
                exercise_status text NOT NULL CHECK (exercise_status IN ('valid', 'missing', 'multiple', 'unresolved', 'unavailable', 'malformed')),
                workout_status text NOT NULL CHECK (workout_status IN ('valid', 'missing', 'multiple', 'unresolved', 'unavailable', 'malformed')),
                PRIMARY KEY (entry_id, run_id),
                FOREIGN KEY (run_id, entry_id) REFERENCES bronze.source_records(run_id, page_id)
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.validation_issues (
                run_id uuid NOT NULL REFERENCES bronze.ingestion_runs(run_id),
                source_name text NOT NULL CHECK (source_name IN ('exercise_entries', 'workout_log', 'exercise')),
                page_id uuid NOT NULL, reason text NOT NULL CHECK (reason <> ''),
                PRIMARY KEY (run_id, source_name, page_id, reason)
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.processed_runs (
                run_id uuid PRIMARY KEY REFERENCES bronze.ingestion_runs(run_id),
                processed_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
            )$ddl$, target_schema);
        EXECUTE format('CREATE INDEX measurement_versions_run_idx ON %I.measurement_versions (run_id)', target_schema);
        EXECUTE format('CREATE INDEX relationship_history_run_idx ON %I.relationship_history (run_id)', target_schema);
        EXECUTE format('CREATE INDEX validation_issues_record_idx ON %I.validation_issues (source_name, page_id)', target_schema);
        EXECUTE format('CREATE INDEX exercise_entries_exercise_idx ON %I.exercise_entries (accepted_exercise_id)', target_schema);
        EXECUTE format('CREATE INDEX exercise_entries_workout_idx ON %I.exercise_entries (accepted_workout_session_id)', target_schema);
    END LOOP;

    -- Prevent concurrent DDL while existing definitions and privileges are read.
    LOCK TABLE silver.exercises, silver.workout_sessions, silver.exercise_entries,
        silver.measurement_versions, silver.relationship_history, silver.validation_issues,
        silver.processed_runs IN ACCESS EXCLUSIVE MODE;

    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'silver' AND c.relkind IN ('r','p','v','m','f','S')
          AND (c.relname NOT IN ('exercises','workout_sessions','exercise_entries','measurement_versions','relationship_history','validation_issues','processed_runs')
               OR c.relkind <> 'r' OR c.relpersistence <> 'p' OR c.relowner <> owner_id
               OR c.relrowsecurity OR c.relforcerowsecurity OR c.relispartition)
    ) OR EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'silver'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclnamespace = 'silver'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'silver'::regnamespace)
                 OR inhparent IN (SELECT oid FROM pg_class WHERE relnamespace = 'silver'::regnamespace))
      OR EXISTS (SELECT 1 FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'silver'::regnamespace))
      OR EXISTS (SELECT 1 FROM pg_rewrite WHERE ev_class IN (SELECT oid FROM pg_class WHERE relnamespace = 'silver'::regnamespace)) THEN
        RAISE EXCEPTION 'Existing Silver objects are incompatible.';
    END IF;

    IF EXISTS (
        WITH columns AS (
            SELECT n.nspname, c.relname, a.attnum, a.attname, a.atttypid, a.atttypmod,
                   a.attnotnull, a.attidentity, a.attgenerated, a.attcollation,
                   a.atthasmissing, a.attisdropped, a.attacl,
                   pg_get_expr(d.adbin, d.adrelid) AS default_expression
            FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE n.nspname IN ('silver', scratch_schema) AND c.relkind = 'r' AND a.attnum > 0
        )
        SELECT 1 FROM (SELECT * FROM columns WHERE nspname = 'silver') a
        FULL JOIN (SELECT * FROM columns WHERE nspname = scratch_schema) e
          ON a.relname = e.relname AND a.attnum = e.attnum
        WHERE a.attname IS DISTINCT FROM e.attname OR a.atttypid IS DISTINCT FROM e.atttypid
           OR a.atttypmod IS DISTINCT FROM e.atttypmod OR a.attnotnull IS DISTINCT FROM e.attnotnull
           OR a.attidentity IS DISTINCT FROM e.attidentity OR a.attgenerated IS DISTINCT FROM e.attgenerated
           OR a.attcollation IS DISTINCT FROM e.attcollation OR a.atthasmissing IS DISTINCT FROM e.atthasmissing
           OR a.attisdropped IS DISTINCT FROM e.attisdropped OR a.attacl IS NOT NULL
           OR a.default_expression IS DISTINCT FROM e.default_expression
    ) OR EXISTS (
        WITH constraints AS (
            SELECT n.nspname, c.relname, k.conname, k.contype, k.convalidated, k.conenforced,
                   k.condeferrable, k.condeferred, k.conparentid,
                   replace(replace(pg_get_constraintdef(k.oid), 'silver.', '@.'), scratch_schema || '.', '@.') AS definition
            FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname IN ('silver', scratch_schema)
        )
        SELECT 1 FROM (SELECT * FROM constraints WHERE nspname = 'silver') a
        FULL JOIN (SELECT * FROM constraints WHERE nspname = scratch_schema) e USING (relname, conname)
        WHERE a.contype IS DISTINCT FROM e.contype OR a.definition IS DISTINCT FROM e.definition
           OR a.convalidated IS DISTINCT FROM e.convalidated OR a.conenforced IS DISTINCT FROM e.conenforced
           OR a.condeferrable IS DISTINCT FROM e.condeferrable OR a.condeferred IS DISTINCT FROM e.condeferred
           OR a.conparentid IS DISTINCT FROM e.conparentid
    ) OR EXISTS (
        WITH indexes AS (
            SELECT n.nspname, t.relname, i.relname AS index_name, x.indisvalid, x.indisready,
                   replace(replace(pg_get_indexdef(i.oid), 'silver.', '@.'), scratch_schema || '.', '@.') AS definition
            FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname IN ('silver', scratch_schema)
        )
        SELECT 1 FROM (SELECT * FROM indexes WHERE nspname = 'silver') a
        FULL JOIN (SELECT * FROM indexes WHERE nspname = scratch_schema) e USING (relname, index_name)
        WHERE a.definition IS DISTINCT FROM e.definition OR a.indisvalid IS DISTINCT FROM e.indisvalid
           OR a.indisready IS DISTINCT FROM e.indisready
    ) THEN
        RAISE EXCEPTION 'Existing Silver table, constraint, or index definitions are incompatible.';
    END IF;

    -- A Gold role alone is not an installation: require the complete ACL
    -- across all three schemas, or reject partial and excessive grants.
    SELECT oid INTO gold_id FROM pg_roles WHERE rolname =
        CASE current_database() WHEN 'gym_v2_dev' THEN 'gym_v2_dev_gold_runtime'
                                ELSE 'gym_v2_test_gold_runtime' END;
    gold_installed := EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'gold');
    IF gold_installed THEN
        IF gold_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM pg_roles WHERE oid = gold_id AND rolcanlogin
              AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member = gold_id OR roleid = gold_id)
          OR NOT has_database_privilege(gold_id, current_database(), 'CONNECT')
          -- CONNECT must not be delegable, even to another otherwise restricted role.
          OR has_database_privilege(gold_id, current_database(), 'CONNECT WITH GRANT OPTION')
          OR has_database_privilege(gold_id, other_database, 'CONNECT')
          OR has_database_privilege(gold_id, current_database(), 'CREATE')
          OR has_database_privilege(gold_id, current_database(), 'TEMPORARY')
          OR has_database_privilege(gold_id, other_database, 'CREATE')
          OR has_database_privilege(gold_id, other_database, 'TEMPORARY')
          OR NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'gold' AND nspowner = owner_id)
          OR EXISTS (
            WITH objects(scope, object_name) AS (
              VALUES ('bronze','ingestion_runs'),('bronze','source_records'),
                ('silver','exercises'),('silver','workout_sessions'),('silver','exercise_entries'),
                ('silver','measurement_versions'),('silver','relationship_history'),('silver','validation_issues'),('silver','processed_runs'),
                ('gold','exercise_progression'),('gold','workout_duration'),('gold','publication_state'),('gold','daily_exercise_progression')
            ), expected(scope, object_name, grantee, grantor, privilege_type, is_grantable) AS (
              SELECT s, s, owner_id, owner_id, p, false
                FROM unnest(ARRAY['bronze','silver','gold']) s CROSS JOIN unnest(ARRAY['USAGE','CREATE']) p
              UNION ALL SELECT o.scope, o.object_name, owner_id, owner_id, p, false FROM objects o
                CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p
              UNION ALL SELECT s, s, runtime_id, owner_id, 'USAGE', false FROM unnest(ARRAY['bronze','silver']) s
              UNION ALL SELECT o.scope, o.object_name, runtime_id, owner_id, p, false FROM objects o
                CROSS JOIN unnest(ARRAY['SELECT','INSERT']) p WHERE o.scope IN ('bronze','silver')
              UNION ALL SELECT 'silver', t, runtime_id, owner_id, 'UPDATE', false
                FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries']) t
              UNION ALL SELECT s, s, gold_id, owner_id, 'USAGE', false FROM unnest(ARRAY['bronze','silver','gold']) s
              UNION ALL SELECT o.scope, o.object_name, gold_id, owner_id, 'SELECT', false FROM objects o
                WHERE o.scope <> 'silver' OR o.object_name NOT IN ('relationship_history','validation_issues')
              UNION ALL SELECT 'gold', t, gold_id, owner_id, p, false
                FROM unnest(ARRAY['exercise_progression','workout_duration']) t CROSS JOIN unnest(ARRAY['INSERT','DELETE']) p
              UNION ALL SELECT 'gold', 'publication_state', gold_id, owner_id, p, false FROM unnest(ARRAY['INSERT','UPDATE']) p
              UNION ALL SELECT 'gold', 'gold', reporting_id, owner_id, 'USAGE', false WHERE reporting_installed
              UNION ALL SELECT 'gold', t, reporting_id, owner_id, 'SELECT', false
                FROM unnest(ARRAY['daily_exercise_progression','workout_duration','publication_state']) t WHERE reporting_installed
            ), actual AS (
              SELECT n.nspname::text AS scope, n.nspname::text AS object_name,
                     a.grantee, a.grantor, a.privilege_type, a.is_grantable
                FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
                WHERE n.nspname IN ('bronze','silver','gold')
              UNION ALL SELECT n.nspname::text, c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
                     LATERAL aclexplode(coalesce(c.relacl, acldefault(CASE WHEN c.relkind = 'S' THEN 's'::"char" ELSE 'r'::"char" END, c.relowner))) a
                WHERE n.nspname IN ('bronze','silver','gold') AND c.relkind IN ('r','p','v','m','f','S')
            )
            SELECT 1 FROM expected e FULL JOIN actual a
              USING (scope, object_name, grantee, grantor, privilege_type, is_grantable)
            WHERE e.scope IS NULL OR a.scope IS NULL
          ) THEN
            RAISE EXCEPTION 'Gold installation has incomplete or unauthorized cross-layer grants.';
        END IF;
    ELSIF gold_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a
        WHERE n.nspname IN ('bronze','silver') AND a.grantee = gold_id
        UNION ALL
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace,
             LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
        WHERE n.nspname IN ('bronze','silver') AND c.relkind IN ('r','p','v','m','f') AND a.grantee = gold_id
    ) THEN
        RAISE EXCEPTION 'Gold grants without a complete installation are incompatible.';
    END IF;

    -- A previously installed schema must have exactly its approved grants;
    -- otherwise setup would conceal a privilege drift by silently repairing it.
    IF EXISTS (
        WITH expected(object_name, grantee, grantor, privilege_type, is_grantable) AS (
            SELECT 'silver'::text, owner_id, owner_id, p, false FROM unnest(ARRAY['USAGE','CREATE']) p
            UNION ALL SELECT c.relname::text, owner_id, owner_id, p, false
                FROM pg_class c CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p
                WHERE c.relnamespace = 'silver'::regnamespace AND c.relkind = 'r'
            UNION ALL SELECT 'silver', runtime_id, owner_id, 'USAGE', false WHERE NOT schema_missing
            UNION ALL SELECT c.relname::text, runtime_id, owner_id, p, false
                FROM pg_class c CROSS JOIN unnest(ARRAY['SELECT','INSERT']) p
                WHERE NOT schema_missing AND c.relnamespace = 'silver'::regnamespace AND c.relkind = 'r'
            UNION ALL SELECT c.relname::text, runtime_id, owner_id, 'UPDATE', false
                FROM pg_class c WHERE NOT schema_missing AND c.relnamespace = 'silver'::regnamespace
                AND c.relname IN ('exercises','workout_sessions','exercise_entries')
            UNION ALL SELECT 'silver', gold_id, owner_id, 'USAGE', false WHERE gold_installed
            UNION ALL SELECT t, gold_id, owner_id, 'SELECT', false
                FROM unnest(ARRAY['exercises','workout_sessions','exercise_entries','measurement_versions','processed_runs']) t
                WHERE gold_installed
        ), actual AS (
            SELECT 'silver'::text AS object_name, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a WHERE n.nspname = 'silver'
            UNION ALL SELECT c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_class c, LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
            WHERE c.relnamespace = 'silver'::regnamespace AND c.relkind = 'r'
        )
        SELECT 1 FROM expected e FULL JOIN actual a USING (object_name, grantee, grantor, privilege_type, is_grantable)
        WHERE e.object_name IS NULL OR a.object_name IS NULL
    ) THEN RAISE EXCEPTION 'Existing Silver grants are incompatible.'; END IF;

    EXECUTE format('DROP SCHEMA %I CASCADE', scratch_schema);
    RESET ROLE;
    IF has_database_privilege(owner_id, current_database(), 'CREATE') THEN
        RAISE EXCEPTION 'Temporary Silver setup privileges were not removed.';
    END IF;
END;
$silver_schema$;
