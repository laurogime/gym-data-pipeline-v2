-- Included by 007: definitions and permissions are one transaction.
\set ON_ERROR_STOP on

DO $gold_schema$
DECLARE
    owner_role text;
    runtime_role text;
    reporting_id oid;
    other_reporting_id oid;
    other_reporting_database text;
    reporting_installed boolean;
    owner_id oid;
    runtime_id oid;
    scratch_schema text := 'gold_setup_check_' || pg_backend_pid()::text;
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
        RAISE EXCEPTION 'Gold setup requires the approved administrator and loopback PostgreSQL 18 endpoint.';
    END IF;
    CASE current_database()
        WHEN 'gym_v2_dev' THEN owner_role := 'gym_v2_dev_owner'; runtime_role := 'gym_v2_dev_gold_runtime';
        WHEN 'gym_v2_test' THEN owner_role := 'gym_v2_test_owner'; runtime_role := 'gym_v2_test_gold_runtime';
        ELSE RAISE EXCEPTION 'Gold setup rejected an unsupported database.';
    END CASE;
    SELECT oid INTO owner_id FROM pg_roles WHERE rolname = owner_role
      AND NOT (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    SELECT oid INTO runtime_id FROM pg_roles WHERE rolname = runtime_role AND rolcanlogin
      AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF owner_id IS NULL OR runtime_id IS NULL
       OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member IN (owner_id, runtime_id) OR roleid IN (owner_id, runtime_id))
       OR has_database_privilege(owner_id, current_database(), 'CREATE') THEN
        RAISE EXCEPTION 'Gold setup requires the approved owner and restricted runtime roles.';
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

    schema_missing := NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'gold');
    IF NOT schema_missing AND NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'gold' AND nspowner = owner_id) THEN
        RAISE EXCEPTION 'Existing Gold schema ownership is incompatible.';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = scratch_schema) THEN
        RAISE EXCEPTION 'Gold setup verification namespace is already in use.';
    END IF;
    -- Build a reference under the same owner; do not repair an existing schema.
    -- The administrator creates owner-assigned schemas without granting the
    -- owner transient database CREATE privileges during definition checks.
    EXECUTE format('CREATE SCHEMA %I AUTHORIZATION %I', scratch_schema, owner_role);
    IF schema_missing THEN
        EXECUTE format('CREATE SCHEMA gold AUTHORIZATION %I', owner_role);
    END IF;
    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    FOREACH target_schema IN ARRAY CASE WHEN schema_missing THEN ARRAY[scratch_schema, 'gold'] ELSE ARRAY[scratch_schema] END LOOP
        EXECUTE format($ddl$
            CREATE TABLE %1$I.exercise_progression (
                workout_session_id uuid NOT NULL, exercise_id uuid NOT NULL,
                session_name text, exercise_name text, session_created_at timestamptz,
                reporting_date date, week_start date,
                weight_kg numeric NOT NULL CHECK (weight_kg >= 0 AND weight_kg NOT IN ('Infinity'::numeric, 'NaN'::numeric)),
                reps numeric NOT NULL CHECK (reps > 0 AND reps = trunc(reps) AND reps NOT IN ('Infinity'::numeric, 'NaN'::numeric)),
                winning_entry_id uuid NOT NULL, winning_set_number smallint NOT NULL CHECK (winning_set_number IN (1, 2)),
                measurement_version bigint NOT NULL CHECK (measurement_version > 0), measurement_run_id uuid NOT NULL,
                PRIMARY KEY (workout_session_id, exercise_id),
                CHECK ((reporting_date IS NULL) = (week_start IS NULL)),
                CHECK (reporting_date IS NULL OR (week_start = date_trunc('week', reporting_date::timestamp)::date))
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.workout_duration (
                workout_session_id uuid PRIMARY KEY, session_name text, session_created_at timestamptz,
                reporting_date date, week_start date,
                eligible_entry_count bigint NOT NULL CHECK (eligible_entry_count >= 0),
                timestamped_entry_count bigint NOT NULL CHECK (timestamped_entry_count >= 0 AND timestamped_entry_count <= eligible_entry_count),
                earliest_entry_at timestamptz, latest_entry_at timestamptz, duration_seconds numeric,
                duration_status text NOT NULL CHECK (duration_status IN ('INSUFFICIENT_DATA', 'SUSPECT_TIMESTAMP', 'INVALID', 'VALID')),
                CHECK ((reporting_date IS NULL) = (week_start IS NULL)),
                CHECK (reporting_date IS NULL OR (week_start = date_trunc('week', reporting_date::timestamp)::date)),
                CHECK ((timestamped_entry_count = 0 AND earliest_entry_at IS NULL AND latest_entry_at IS NULL)
                    OR (timestamped_entry_count > 0 AND earliest_entry_at IS NOT NULL AND latest_entry_at IS NOT NULL AND earliest_entry_at <= latest_entry_at)),
                CHECK ((timestamped_entry_count < 2 AND duration_status = 'INSUFFICIENT_DATA' AND duration_seconds IS NULL)
                    OR (timestamped_entry_count >= 2 AND (
                        (duration_status = 'SUSPECT_TIMESTAMP' AND EXTRACT(EPOCH FROM latest_entry_at - earliest_entry_at) < 300 AND duration_seconds IS NULL)
                        OR (duration_status = 'INVALID' AND EXTRACT(EPOCH FROM latest_entry_at - earliest_entry_at) > 36000 AND duration_seconds IS NULL)
                        OR (duration_status = 'VALID' AND EXTRACT(EPOCH FROM latest_entry_at - earliest_entry_at) BETWEEN 300 AND 36000
                            AND duration_seconds IS NOT NULL AND duration_seconds = EXTRACT(EPOCH FROM latest_entry_at - earliest_entry_at)))))
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE TABLE %1$I.publication_state (
                singleton boolean PRIMARY KEY CHECK (singleton),
                source_run_id uuid NOT NULL, source_started_at timestamptz NOT NULL,
                source_completed_at timestamptz NOT NULL, silver_processed_at timestamptz NOT NULL,
                processed_run_count bigint NOT NULL CHECK (processed_run_count > 0),
                progression_row_count bigint NOT NULL CHECK (progression_row_count >= 0),
                duration_row_count bigint NOT NULL CHECK (duration_row_count >= 0),
                published_at timestamptz NOT NULL,
                CHECK (source_started_at <= source_completed_at)
            )$ddl$, target_schema);
        EXECUTE format($ddl$
            CREATE VIEW %1$I.daily_exercise_progression AS
            SELECT workout_session_id, exercise_id, session_name, exercise_name, session_created_at,
                   reporting_date, week_start, weight_kg, reps, winning_entry_id, winning_set_number,
                   measurement_version, measurement_run_id
            FROM (
                SELECT p.*, row_number() OVER (PARTITION BY exercise_id, reporting_date
                    ORDER BY weight_kg DESC, reps DESC, workout_session_id ASC) AS daily_rank
                FROM %1$I.exercise_progression p WHERE reporting_date IS NOT NULL
            ) ranked WHERE daily_rank = 1
        $ddl$, target_schema);
    END LOOP;

    LOCK TABLE gold.exercise_progression, gold.workout_duration, gold.publication_state IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'gold' AND c.relkind IN ('r','p','v','m','f','S')
          AND (c.relname NOT IN ('exercise_progression','workout_duration','publication_state','daily_exercise_progression')
               OR c.relkind <> CASE WHEN c.relname = 'daily_exercise_progression' THEN 'v' ELSE 'r' END
               OR c.relpersistence <> 'p' OR c.relowner <> owner_id OR c.relrowsecurity OR c.relforcerowsecurity OR c.relispartition)
    ) OR EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'gold'::regnamespace)
      -- Tables and the view automatically own composite and array types.
      -- Other types or schema-owned objects are drift, not setup inputs.
      OR EXISTS (
          SELECT 1 FROM pg_type t
          WHERE t.typnamespace = 'gold'::regnamespace AND NOT EXISTS (
              SELECT 1 FROM pg_class c JOIN pg_type row_type ON row_type.oid = c.reltype
              WHERE c.relnamespace = 'gold'::regnamespace AND c.relkind IN ('r', 'v')
                AND c.relname IN ('exercise_progression', 'workout_duration', 'publication_state', 'daily_exercise_progression')
                AND (t.oid = row_type.oid OR (t.oid = row_type.typarray AND t.typelem = row_type.oid))
          )
      )
      OR EXISTS (SELECT 1 FROM pg_operator WHERE oprnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_opclass WHERE opcnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_opfamily WHERE opfnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_collation WHERE collnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_conversion WHERE connamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_ts_dict WHERE dictnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_ts_parser WHERE prsnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_ts_template WHERE tmplnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_extension WHERE extnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid IN
                 (SELECT oid FROM pg_class WHERE relnamespace = 'gold'::regnamespace))
      OR EXISTS (SELECT 1 FROM pg_default_acl WHERE defaclnamespace = 'gold'::regnamespace)
      OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'gold'::regnamespace)
                 OR inhparent IN (SELECT oid FROM pg_class WHERE relnamespace = 'gold'::regnamespace))
      OR EXISTS (SELECT 1 FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN (SELECT oid FROM pg_class WHERE relnamespace = 'gold'::regnamespace))
      OR EXISTS (SELECT 1 FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class WHERE c.relnamespace = 'gold'::regnamespace
                 AND (c.relkind <> 'v' OR r.rulename <> '_RETURN')) THEN
        RAISE EXCEPTION 'Existing Gold objects are incompatible.';
    END IF;
    IF EXISTS (
        -- Reloptions include view security settings, so changed options cannot
        -- be accepted merely because the view still returns the same columns.
        SELECT 1 FROM pg_class a JOIN pg_namespace an ON an.oid = a.relnamespace
        FULL JOIN (
            SELECT c.* FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = scratch_schema AND c.relkind IN ('r','v')
        ) e ON e.relname = a.relname
        WHERE an.nspname = 'gold' AND a.relkind IN ('r','v')
          AND (a.reloptions IS DISTINCT FROM e.reloptions OR a.reltablespace IS DISTINCT FROM e.reltablespace
               OR a.relreplident IS DISTINCT FROM e.relreplident)
    ) OR EXISTS (
        WITH columns AS (
            SELECT n.nspname, c.relname, a.attnum, a.attname, a.atttypid, a.atttypmod,
                   a.attnotnull, a.attidentity, a.attgenerated, a.attcollation, a.atthasmissing,
                   a.attisdropped, a.attacl, pg_get_expr(d.adbin, d.adrelid) AS default_expression
            FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE n.nspname IN ('gold', scratch_schema) AND c.relkind IN ('r','v') AND a.attnum > 0
        )
        SELECT 1 FROM (SELECT * FROM columns WHERE nspname = 'gold') a
        FULL JOIN (SELECT * FROM columns WHERE nspname = scratch_schema) e ON a.relname = e.relname AND a.attnum = e.attnum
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
                   replace(replace(pg_get_constraintdef(k.oid), 'gold.', '@.'), scratch_schema || '.', '@.') AS definition
            FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('gold', scratch_schema)
        )
        SELECT 1 FROM (SELECT * FROM constraints WHERE nspname = 'gold') a
        FULL JOIN (SELECT * FROM constraints WHERE nspname = scratch_schema) e USING (relname, conname)
        WHERE a.contype IS DISTINCT FROM e.contype OR a.definition IS DISTINCT FROM e.definition
           OR a.convalidated IS DISTINCT FROM e.convalidated OR a.conenforced IS DISTINCT FROM e.conenforced
           OR a.condeferrable IS DISTINCT FROM e.condeferrable OR a.condeferred IS DISTINCT FROM e.condeferred
           OR a.conparentid IS DISTINCT FROM e.conparentid
    ) OR EXISTS (
        WITH indexes AS (
            SELECT n.nspname, t.relname, i.relname AS index_name, x.indisvalid, x.indisready,
                   replace(replace(pg_get_indexdef(i.oid), 'gold.', '@.'), scratch_schema || '.', '@.') AS definition
            FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace WHERE n.nspname IN ('gold', scratch_schema)
        )
        SELECT 1 FROM (SELECT * FROM indexes WHERE nspname = 'gold') a
        FULL JOIN (SELECT * FROM indexes WHERE nspname = scratch_schema) e USING (relname, index_name)
        WHERE a.definition IS DISTINCT FROM e.definition OR a.indisvalid IS DISTINCT FROM e.indisvalid
           OR a.indisready IS DISTINCT FROM e.indisready
    ) OR replace(pg_get_viewdef('gold.daily_exercise_progression'::regclass), 'gold.', '@.') IS DISTINCT FROM
         replace(pg_get_viewdef(format('%I.daily_exercise_progression', scratch_schema)::regclass), scratch_schema || '.', '@.') THEN
        RAISE EXCEPTION 'Existing Gold table, constraint, index, or view definitions are incompatible.';
    END IF;
    IF EXISTS (
        WITH expected(object_name, grantee, grantor, privilege_type, is_grantable) AS (
            SELECT 'gold'::text, owner_id, owner_id, p, false FROM unnest(ARRAY['USAGE','CREATE']) p
            UNION ALL SELECT t.object_name, owner_id, owner_id, p, false
                FROM unnest(ARRAY['exercise_progression','workout_duration','publication_state','daily_exercise_progression']) t(object_name)
                CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER','MAINTAIN']) p
            UNION ALL SELECT 'gold', runtime_id, owner_id, 'USAGE', false WHERE NOT schema_missing
            UNION ALL SELECT t.object_name, runtime_id, owner_id, p, false
                FROM unnest(ARRAY['exercise_progression','workout_duration']) t(object_name)
                CROSS JOIN unnest(ARRAY['SELECT','INSERT','DELETE']) p WHERE NOT schema_missing
            UNION ALL SELECT 'publication_state', runtime_id, owner_id, p, false
                FROM unnest(ARRAY['SELECT','INSERT','UPDATE']) p WHERE NOT schema_missing
            UNION ALL SELECT 'daily_exercise_progression', runtime_id, owner_id, 'SELECT', false WHERE NOT schema_missing
            UNION ALL SELECT 'gold', reporting_id, owner_id, 'USAGE', false WHERE reporting_installed
            UNION ALL SELECT t, reporting_id, owner_id, 'SELECT', false
                FROM unnest(ARRAY['daily_exercise_progression','workout_duration','publication_state']) t WHERE reporting_installed
        ), actual AS (
            SELECT 'gold'::text AS object_name, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a WHERE n.nspname = 'gold'
            UNION ALL SELECT c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_class c, LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a
            WHERE c.relnamespace = 'gold'::regnamespace AND c.relkind IN ('r','v')
        )
        SELECT 1 FROM expected e FULL JOIN actual a USING (object_name, grantee, grantor, privilege_type, is_grantable)
        WHERE e.object_name IS NULL OR a.object_name IS NULL
    ) THEN RAISE EXCEPTION 'Existing Gold grants are incompatible.'; END IF;
    EXECUTE format('DROP SCHEMA %I CASCADE', scratch_schema);
    RESET ROLE;
    IF has_database_privilege(owner_id, current_database(), 'CREATE') THEN
        RAISE EXCEPTION 'Temporary Gold setup privileges were not removed.';
    END IF;
END;
$gold_schema$;
