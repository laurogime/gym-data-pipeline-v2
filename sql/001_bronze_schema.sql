-- Definition phase. Normally included by 002_bronze_permissions.sql so both
-- phases commit together. A standalone DO statement is also atomic.
\set ON_ERROR_STOP on

DO $bronze_schema$
DECLARE
    target_database text := current_database();
    owner_role text;
    runtime_role text;
    other_database text;
    owner_id oid;
    runtime_id oid;
    schema_missing boolean;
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
    IF to_regclass('bronze.ingestion_runs') IS NULL THEN
        CREATE TABLE bronze.ingestion_runs (
            run_id uuid PRIMARY KEY,
            started_at timestamptz NOT NULL,
            extraction_completed_at timestamptz NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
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
        ), actual AS (
            SELECT c.relname::text AS table_name, a.attnum AS position,
                   a.attname::text AS column_name, a.atttypid AS type_id,
                   a.attnotnull AS not_null, pg_get_expr(d.adbin, d.adrelid) AS default_expression,
                   a.attidentity, a.attgenerated, a.atttypmod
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

    -- Allow either the ungranted definition phase or the exact runtime grants.
    -- Never silently repair broad existing grants or unexpected default ACLs.
    IF EXISTS (
        SELECT 1 FROM pg_namespace AS n,
             LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) AS a
        WHERE n.nspname = 'bronze' AND a.grantee <> owner_id
          AND (a.grantee <> runtime_id OR a.privilege_type <> 'USAGE' OR a.is_grantable)
    ) OR EXISTS (
        SELECT 1 FROM pg_class AS c,
             LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) AS a
        WHERE c.oid IN ('bronze.ingestion_runs'::regclass, 'bronze.source_records'::regclass)
          AND a.grantee <> owner_id
          AND (a.grantee <> runtime_id OR a.privilege_type NOT IN ('SELECT', 'INSERT') OR a.is_grantable)
    ) THEN
        RAISE EXCEPTION 'Existing Bronze object grants are incompatible.';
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