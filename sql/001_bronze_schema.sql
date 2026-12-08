-- Definition phase. Normally included by 002_bronze_permissions.sql so both
-- phases commit together. A standalone DO statement is also atomic.
\set ON_ERROR_STOP on

DO $bronze_schema$
DECLARE
    target_database text := current_database();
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
    schema_missing boolean;
    manifest_exists boolean;
BEGIN
    -- Fail before changing anything if the connection is not approved setup.
    PERFORM set_config('search_path', 'pg_catalog', true);
    IF session_user <> 'postgres' OR current_user <> 'postgres'
       OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname = session_user) THEN
        RAISE EXCEPTION 'Bronze setup requires the postgres administrator.';
    END IF;
    IF current_setting('server_version_num')::integer / 10000 <> 18 THEN
        RAISE EXCEPTION 'Bronze setup requires PostgreSQL 18.';
    END IF;
    IF inet_server_addr() IS NULL
       OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
       OR inet_server_port() IS DISTINCT FROM 5432 THEN
        RAISE EXCEPTION 'Bronze setup requires the approved loopback TCP endpoint.';
    END IF;
    CASE target_database
        WHEN 'gym_v2_dev' THEN
            owner_role := 'gym_v2_dev_owner';
            runtime_role := 'gym_v2_dev_runtime';
            other_database := 'gym_v2_test';
        WHEN 'gym_v2_test' THEN
            owner_role := 'gym_v2_test_owner';
            runtime_role := 'gym_v2_test_runtime';
            other_database := 'gym_v2_dev';
        ELSE
            RAISE EXCEPTION 'Bronze setup rejected an unsupported database.';
    END CASE;
    IF NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = other_database)
       OR NOT EXISTS (
           SELECT 1 FROM pg_database
           WHERE datname = target_database
             AND pg_get_userbyid(datdba) = 'postgres'
             AND pg_encoding_to_char(encoding) = 'UTF8'
       ) THEN
        RAISE EXCEPTION 'The approved Issue 14 databases are required.';
    END IF;
    SELECT oid INTO runtime_id FROM pg_roles
    WHERE rolname = runtime_role AND rolcanlogin
      AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF runtime_id IS NULL THEN
        RAISE EXCEPTION 'The approved restricted runtime role is required.';
    END IF;
    IF NOT has_database_privilege(runtime_id, target_database, 'CONNECT')
       OR has_database_privilege(runtime_id, other_database, 'CONNECT')
       OR has_database_privilege(runtime_id, target_database, 'CREATE')
       OR has_database_privilege(runtime_id, target_database, 'TEMPORARY')
       OR EXISTS (
           SELECT 1 FROM pg_database AS d,
                LATERAL aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) AS a
           WHERE d.datname IN (target_database, other_database) AND a.grantee = 0
       ) THEN
        RAISE EXCEPTION 'Issue 14 database privilege boundaries must be preserved.';
    END IF;

    -- Owner roles cannot log in, inherit another role's authority, or delegate
    -- ownership to unapproved members. The superuser needs no membership grant.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = owner_role) THEN
        EXECUTE format(
            'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS',
            owner_role
        );
    END IF;
    SELECT oid INTO owner_id FROM pg_roles
    WHERE rolname = owner_role
      AND NOT (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls);
    IF owner_id IS NULL OR EXISTS (
        SELECT 1 FROM pg_auth_members WHERE member = owner_id OR roleid = owner_id
    ) THEN
        RAISE EXCEPTION 'The Bronze owner role has incompatible attributes or memberships.';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname IN ('gym_v2_dev_owner', 'gym_v2_test_owner')
          AND pg_has_role(runtime_id, oid, 'MEMBER')
    ) THEN
        RAISE EXCEPTION 'Runtime roles must not belong to Bronze owner roles.';
    END IF;
    IF has_database_privilege(owner_id, target_database, 'CREATE') THEN
        RAISE EXCEPTION 'The Bronze owner has an unexpected database CREATE privilege.';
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

    schema_missing := NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'bronze');
    IF NOT schema_missing AND NOT EXISTS (
        SELECT 1 FROM pg_namespace WHERE nspname = 'bronze' AND nspowner = owner_id
    ) THEN
        RAISE EXCEPTION 'Existing Bronze schema ownership is incompatible.';
    END IF;
    -- A temporary database CREATE grant lets the non-login owner create its own
    -- schema. It is revoked before this atomic definition phase can succeed.
    IF schema_missing THEN
        EXECUTE format('GRANT CREATE ON DATABASE %I TO %I', target_database, owner_role);
    END IF;
    EXECUTE format('SET LOCAL ROLE %I', owner_role);
    IF schema_missing THEN
        EXECUTE format('CREATE SCHEMA bronze AUTHORIZATION %I', owner_role);
    END IF;
    -- An existing schema must already contain both approved tables. Creating a
    -- missing table here would conceal drift instead of upgrading the old schema.
    IF NOT schema_missing AND (
        to_regclass('bronze.ingestion_runs') IS NULL
        OR to_regclass('bronze.source_records') IS NULL
    ) THEN
        RAISE EXCEPTION 'Existing Bronze schema is missing a required table.';
    END IF;
    IF to_regclass('bronze.ingestion_runs') IS NULL THEN
        CREATE TABLE bronze.ingestion_runs (
            run_id uuid PRIMARY KEY,
            started_at timestamptz NOT NULL,
            extraction_completed_at timestamptz NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
            source_manifest jsonb,
            CONSTRAINT ingestion_runs_time_order_check
                CHECK (extraction_completed_at >= started_at)
        );
    END IF;
    IF to_regclass('bronze.source_records') IS NULL THEN
        CREATE TABLE bronze.source_records (
            run_id uuid NOT NULL,
            page_id uuid NOT NULL,
            source_name text NOT NULL,
            database_id uuid NOT NULL,
            data_source_id uuid NOT NULL,
            source_created_at timestamptz NOT NULL,
            source_last_edited_at timestamptz NOT NULL,
            payload jsonb NOT NULL,
            CONSTRAINT source_records_pkey PRIMARY KEY (run_id, page_id),
            CONSTRAINT source_records_run_id_fkey FOREIGN KEY (run_id)
                REFERENCES bronze.ingestion_runs (run_id) ON DELETE RESTRICT,
            CONSTRAINT source_records_source_name_check CHECK (
                source_name = ANY (ARRAY['exercise_entries'::text, 'workout_log'::text, 'exercise'::text])
            ),
            CONSTRAINT source_records_payload_object_check CHECK (jsonb_typeof(payload) = 'object')
        );
    END IF;

    -- Prevent another setup from changing either table between inspection and
    -- upgrade. The entry point bounds lock and statement waits transactionally.
    LOCK TABLE ONLY bronze.ingestion_runs, ONLY bronze.source_records IN ACCESS EXCLUSIVE MODE;

    -- Existing objects are accepted only after inspecting their definitions;
    -- existence by itself is not evidence that an earlier setup was compatible.
    IF EXISTS (
        SELECT 1 FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = 'bronze'
          AND (
              (c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
               AND c.relname NOT IN ('ingestion_runs', 'source_records'))
              OR (c.relname IN ('ingestion_runs', 'source_records')
                  AND (c.relkind <> 'r' OR c.relpersistence <> 'p' OR c.relowner <> owner_id
                       OR c.relrowsecurity OR c.relforcerowsecurity OR c.relispartition))
          )
    ) OR EXISTS (
        SELECT 1 FROM pg_inherits
        WHERE inhrelid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
           OR inhparent IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
    ) THEN
        RAISE EXCEPTION 'Existing Bronze relations or ownership are incompatible.';
    END IF;
    -- FULL JOIN catches missing and extra columns. IS DISTINCT FROM compares
    -- NULL defaults safely instead of losing differences to SQL's NULL logic.
    -- Accept only the exact original or upgraded shape; a present manifest is
    -- still checked for its position, type, nullability and default below.
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = 'bronze.ingestion_runs'::regclass
          AND attname = 'source_manifest' AND attnum > 0 AND NOT attisdropped
    ) INTO manifest_exists;
    IF EXISTS (
        WITH expected(table_name, position, column_name, type_id, not_null, default_expression) AS (
            VALUES
                ('ingestion_runs', 1, 'run_id', 'uuid'::regtype::oid, true, NULL::text),
                ('ingestion_runs', 2, 'started_at', 'timestamptz'::regtype::oid, true, NULL),
                ('ingestion_runs', 3, 'extraction_completed_at', 'timestamptz'::regtype::oid, true, NULL),
                ('ingestion_runs', 4, 'recorded_at', 'timestamptz'::regtype::oid, true, 'CURRENT_TIMESTAMP'),
                ('source_records', 1, 'run_id', 'uuid'::regtype::oid, true, NULL),
                ('source_records', 2, 'page_id', 'uuid'::regtype::oid, true, NULL),
                ('source_records', 3, 'source_name', 'text'::regtype::oid, true, NULL),
                ('source_records', 4, 'database_id', 'uuid'::regtype::oid, true, NULL),
                ('source_records', 5, 'data_source_id', 'uuid'::regtype::oid, true, NULL),
                ('source_records', 6, 'source_created_at', 'timestamptz'::regtype::oid, true, NULL),
                ('source_records', 7, 'source_last_edited_at', 'timestamptz'::regtype::oid, true, NULL),
                ('source_records', 8, 'payload', 'jsonb'::regtype::oid, true, NULL)
            UNION ALL
            SELECT 'ingestion_runs', 5, 'source_manifest', 'jsonb'::regtype::oid, false, NULL::text
            WHERE manifest_exists
        ), actual AS (
            SELECT c.relname::text AS table_name, a.attnum AS position,
                   a.attname::text AS column_name, a.atttypid AS type_id,
                   a.attnotnull AS not_null, pg_get_expr(d.adbin, d.adrelid) AS default_expression,
                   a.attidentity, a.attgenerated, a.atttypmod,
                   a.attcollation, a.atthasmissing
            FROM pg_attribute AS a JOIN pg_class AS c ON c.oid = a.attrelid
            LEFT JOIN pg_attrdef AS d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            WHERE c.oid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
              AND a.attnum > 0 AND NOT a.attisdropped
        )
        SELECT 1 FROM expected AS e FULL JOIN actual AS a
            ON a.table_name = e.table_name AND a.position = e.position
        WHERE e.column_name IS DISTINCT FROM a.column_name
           OR e.type_id IS DISTINCT FROM a.type_id
           OR e.not_null IS DISTINCT FROM a.not_null
           OR e.default_expression IS DISTINCT FROM a.default_expression
           OR a.attidentity <> '' OR a.attgenerated <> '' OR a.atttypmod <> -1
           -- A changed text collation changes comparisons; a stored missing
           -- value can conceal an earlier ADD COLUMN with a dropped default.
           OR a.attcollation IS DISTINCT FROM (
               SELECT t.typcollation FROM pg_type AS t WHERE t.oid = e.type_id
           ) OR a.atthasmissing
    ) OR EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
          AND attnum > 0 AND (attisdropped OR attacl IS NOT NULL)
    ) THEN
        RAISE EXCEPTION 'Existing Bronze column definitions or column grants are incompatible.';
    END IF;
    IF EXISTS (
        WITH expected(table_name, constraint_name, definition) AS (
            VALUES
                ('ingestion_runs', 'ingestion_runs_pkey', 'PRIMARY KEY (run_id)'),
                ('ingestion_runs', 'ingestion_runs_time_order_check',
                 'CHECK ((extraction_completed_at >= started_at))'),
                ('source_records', 'source_records_pkey', 'PRIMARY KEY (run_id, page_id)'),
                ('source_records', 'source_records_run_id_fkey',
                 'FOREIGN KEY (run_id) REFERENCES bronze.ingestion_runs(run_id) ON DELETE RESTRICT'),
                ('source_records', 'source_records_source_name_check',
                 'CHECK ((source_name = ANY (ARRAY[''exercise_entries''::text, ''workout_log''::text, ''exercise''::text])))'),
                ('source_records', 'source_records_payload_object_check',
                 'CHECK ((jsonb_typeof(payload) = ''object''::text))')
        ), actual AS (
            SELECT c.relname::text AS table_name, k.conname::text AS constraint_name,
                   pg_get_constraintdef(k.oid) AS definition
            FROM pg_constraint AS k JOIN pg_class AS c ON c.oid = k.conrelid
            WHERE c.oid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
              AND k.contype <> 'n'
        )
        SELECT 1 FROM expected AS e FULL JOIN actual AS a
            USING (table_name, constraint_name)
        WHERE e.definition IS DISTINCT FROM a.definition
    ) OR EXISTS (
        -- PostgreSQL 18 also catalogs NOT NULL constraints; attributes above
        -- check their columns, while these flags reject unenforced constraints.
        SELECT 1 FROM pg_constraint
        WHERE conrelid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
          AND (NOT convalidated OR NOT conenforced OR condeferrable OR condeferred OR conparentid <> 0)
    ) THEN
        RAISE EXCEPTION 'Existing Bronze constraints are incompatible.';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_index
        WHERE indrelid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
          AND (NOT indisprimary OR NOT indisvalid OR NOT indisready)
    ) OR EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgrelid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
          AND NOT tgisinternal
    ) OR EXISTS (
        SELECT 1 FROM pg_rewrite
        WHERE ev_class IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
    ) OR EXISTS (
        SELECT 1 FROM pg_proc WHERE pronamespace = 'bronze'::regnamespace
    ) THEN
        RAISE EXCEPTION 'Unexpected Bronze indexes, triggers, rules, or routines require review.';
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

    -- Fresh objects start with owner privileges only. An existing schema must
    -- retain the complete original owner and runtime ACLs, including grantors;
    -- otherwise the permissions phase would silently repair access drift.
    IF EXISTS (
        WITH expected(object_name, grantee, grantor, privilege_type, is_grantable) AS (
            SELECT 'bronze'::text, owner_id, owner_id, p.privilege_type, false
            FROM (VALUES ('USAGE'::text), ('CREATE')) AS p(privilege_type)
            UNION ALL
            SELECT t.object_name, owner_id, owner_id, p.privilege_type, false
            FROM (VALUES ('ingestion_runs'::text), ('source_records')) AS t(object_name)
            CROSS JOIN (VALUES ('SELECT'::text), ('INSERT'), ('UPDATE'), ('DELETE'),
                               ('TRUNCATE'), ('REFERENCES'), ('TRIGGER'), ('MAINTAIN')) AS p(privilege_type)
            UNION ALL
            SELECT 'bronze'::text, runtime_id, owner_id, 'USAGE'::text, false
            WHERE NOT schema_missing
            UNION ALL
            SELECT t.object_name, runtime_id, owner_id, p.privilege_type, false
            FROM (VALUES ('ingestion_runs'::text), ('source_records')) AS t(object_name)
            CROSS JOIN (VALUES ('SELECT'::text), ('INSERT')) AS p(privilege_type)
            WHERE NOT schema_missing
            UNION ALL SELECT 'bronze', gold_id, owner_id, 'USAGE', false WHERE gold_installed
            UNION ALL SELECT t, gold_id, owner_id, 'SELECT', false
                FROM unnest(ARRAY['ingestion_runs','source_records']) t WHERE gold_installed
        ), actual AS (
            SELECT 'bronze'::text AS object_name, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_namespace AS n,
                 LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) AS a
            WHERE n.nspname = 'bronze'
            UNION ALL
            SELECT c.relname::text, a.grantee, a.grantor, a.privilege_type, a.is_grantable
            FROM pg_class AS c,
                 LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) AS a
            WHERE c.oid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
        )
        SELECT 1 FROM expected AS e FULL JOIN actual AS a
            USING (object_name, grantee, grantor, privilege_type, is_grantable)
        WHERE e.object_name IS NULL OR a.object_name IS NULL
    ) OR EXISTS (
        -- Default privileges can affect objects created by a later setup.
        SELECT 1 FROM pg_default_acl
        WHERE (defaclrole = owner_id AND defaclnamespace = 0)
           OR defaclnamespace = 'bronze'::regnamespace
    ) THEN
        RAISE EXCEPTION 'Existing Bronze object or default grants are incompatible.';
    END IF;

    -- Add only after every legacy definition and grant has passed inspection.
    -- NULL preserves existing run rows, which the loader treats as unverifiable
    -- replays. 002 wraps the change and permission checks in one transaction.
    IF NOT manifest_exists THEN
        ALTER TABLE bronze.ingestion_runs ADD COLUMN source_manifest jsonb;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_attribute AS a
        WHERE a.attrelid = 'bronze.ingestion_runs'::regclass
          AND a.attnum = 5 AND a.attname = 'source_manifest'
          AND a.atttypid = 'jsonb'::regtype::oid AND a.atttypmod = -1
          AND a.attcollation = (SELECT typcollation FROM pg_type WHERE oid = 'jsonb'::regtype)
          AND NOT a.attnotnull AND NOT a.attisdropped AND NOT a.atthasmissing
          AND a.attidentity = '' AND a.attgenerated = '' AND a.attacl IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM pg_attrdef AS d
              WHERE d.adrelid = a.attrelid AND d.adnum = a.attnum
          )
    ) THEN
        RAISE EXCEPTION 'Bronze source manifest definition is incompatible.';
    END IF;
    RESET ROLE;
    IF schema_missing THEN
        EXECUTE format('REVOKE CREATE ON DATABASE %I FROM %I', target_database, owner_role);
    END IF;
    IF has_database_privilege(owner_id, target_database, 'CREATE') THEN
        RAISE EXCEPTION 'Temporary owner setup privileges were not removed.';
    END IF;
END;
$bronze_schema$;
