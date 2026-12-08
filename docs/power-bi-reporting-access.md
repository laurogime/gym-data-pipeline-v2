# Read-only PostgreSQL access for Power BI

Issue #26 defines separate reporting logins for the two local Gym databases. The Lead Engineer provisioned and verified both logins and connected Power BI Desktop locally; the recorded scope and remaining gaps are described below. Procedures in this guide are instructions for a future authorized reproduction, not additional execution evidence. The [Gold guide](gold-publication.md) explains publication and the [local PostgreSQL guide](local-postgresql-setup.md) explains protected credentials. The [acceptance checklist](definition-of-done.md) retains its existing execution status.

## Intended access

| Identity | Database | Gold schema | Approved objects |
| --- | --- | --- | --- |
| `gym_v2_dev_reporting` | `gym_v2_dev` | USAGE | SELECT on `daily_exercise_progression`, `workout_duration`, `publication_state` |
| `gym_v2_test_reporting` | `gym_v2_test` | USAGE | SELECT on `daily_exercise_progression`, `workout_duration`, `publication_state` |

Each role is a restricted LOGIN with no superuser, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS, memberships, application-object ownership, grant options, database CREATE or TEMPORARY, or schema CREATE. Neither has access to Bronze, Silver, `gold.exercise_progression`, or the other managed Gym database. PostgreSQL's ordinary system-catalog visibility is not prohibited. This contract does not establish cluster-wide isolation beyond the two managed environments.

The daily view retains its existing owner and view security semantics. Its intended access does not require granting the reporting role direct SELECT on `gold.exercise_progression`. Do not use PUBLIC, broad predefined roles, ALL TABLES, or permissive default privileges as shortcuts. The existing pipeline and Gold runtime grants remain separate.

## Proposed owner setup

Obtain owner authorization before any database operation. Confirm the V2 root, origin, branch, approved loopback endpoint, and target database. Complete the existing M1 Bronze, Silver and Gold installation first. Verify protected backups and the expected role and ACL state; stop on any mismatch. Run the test environment first, separately from development. The SQL entry point requires the local PostgreSQL 18 server, port 5432 and the `postgres` administrator; it uses a transaction, `ON_ERROR_STOP`, bounded timeouts and explicit grants. It does not set or reset passwords.

From the verified repository in Git Bash, select a locally installed `psql` executable without embedding credentials:

```bash
repo_root="$(pwd -W)"
git -C "$repo_root" rev-parse --show-toplevel
git -C "$repo_root" remote get-url origin
PSQL="$(command -v psql.exe || command -v psql || true)"
if [ -z "$PSQL" ]; then PSQL='/path/to/PostgreSQL/bin/psql.exe'; fi
test -x "$PSQL" || { printf '%s\n' 'Set PSQL to the installed PostgreSQL client.' >&2; exit 1; }
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 -f "$repo_root/sql/009_reporting_permissions.sql"
```

After independently verifying the test installation and obtaining separate authorization for development, repeat the command with `-d gym_v2_dev`. A transaction failure must be investigated before retry; do not manually broaden grants or replace application objects. The Silver and Gold definition validators use short-lived administrator-created, owner-assigned reference schemas for comparison; they do not temporarily grant database CREATE to the application owner. The SQL must leave existing application definitions, data, ownership and runtime ACLs unchanged.

Roles created by setup have no usable password until the owner sets one. In a separately opened administrator `psql` session, use `\password gym_v2_test_reporting` or `\password gym_v2_dev_reporting` for the intended role, supplying unique passwords interactively. Never put real passwords in SQL, commands, logs or shared files. If a password file is used for separately authorized tests, follow the [local credential protection and Windows ACL instructions](local-postgresql-setup.md); password files contain plaintext and do not protect against unrestricted processes running as the same Windows account. Do not store an administrator password in a password file or environment variable.

An existing role with no local reporting grants is indistinguishable from a former installation whose grants were completely revoked. Treat this state as unconfigured only after owner review. Any partial installation or excessive permissions must be investigated, not silently repaired; do not blindly rerun setup to conceal drift.

## Power BI Desktop

After separate authorization and successful verification, use **Get Data → PostgreSQL database**, server `localhost:5432`, the designated Gym database, **Import** mode, and Database authentication with the matching reporting login and its protected password. Select only the three approved Gold reporting objects. The view's successful use does not require direct access to its underlying progression table. Power BI stores imported data in the local report, so use synthetic data for shared reports and screenshots. The owner accepted an unencrypted connection for the verified local-only session; this provides no transport encryption and is not a recommendation for remote connections. Dashboard design, construction, refresh, and analytical acceptance remain future work. See Microsoft's [PostgreSQL connector documentation](https://learn.microsoft.com/en-us/power-query/connectors/postgresql) and PostgreSQL's [view privilege rules](https://www.postgresql.org/docs/18/rules-privileges.html).

## Proposed security verification

The results actually reported by the Lead Engineer appear in the evidence section below. For reproduction, perform state-changing or deliberately denied probes only with separate owner approval in an isolated synthetic test environment. Development checks must be read-only. Disable shell tracing; keep credentials, synthetic inventory and identifiers local. Confirm `current_database()`, `session_user` and `current_user` before any operation, and use bounded connection and statement timeouts. Separate ordinary reporting-login tests from administrator-only setup and drift probes. Protect any synthetic fixture with the existing fresh, durable inventory and independently verify scoped cleanup afterward.

The [reporting integration suite](../tests/test_reporting_integration.py) requires both `GYM_V2_RUN_POSTGRES_TESTS=1` and `GYM_V2_RUN_REPORTING_TESTS=1`. Its rollback-protected DDL, DML and GRANT attempts additionally require `GYM_V2_RUN_REPORTING_WRITE_PROBES=1`. Its synthetic publication case also requires `GYM_V2_RUN_GOLD_TESTS=1`, the existing fresh `GYM_V2_GOLD_TEST_INVENTORY`, and an initially empty isolated test database; follow the [Gold inventory prerequisites](gold-publication.md#proposed-synthetic-verification). Those opt-ins authorize no automatic role provisioning. Configure protected test credentials separately, including authentication for a cross-database denial check. For an owner-approved read-only test-identity campaign without synthetic publication or mutation probes:

```bash
GYM_V2_RUN_POSTGRES_TESTS=1 GYM_V2_RUN_REPORTING_TESTS=1 \
GYM_V2_RUN_GOLD_TESTS=0 GYM_V2_RUN_REPORTING_WRITE_PROBES=0 \
  .venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/test_reporting_integration.py -q
```

For the synthetic publication, set the Gold opt-in and fresh inventory as described above. Set the separate write-probe opt-in only after approval of rollback-protected probes; run these only against the verified isolated test database. Run the write probes while the isolated publication-state table is empty: the singleton INSERT probe skips if a row already exists. The opposite-reporting-role assumption probe skips until that role exists; rerun it after the owner has separately provisioned both roles. Skipped assertions remain unverified unless separately executed. Administrator drift and repeated-setup checks remain separate owner-run procedures, not ordinary pytest provisioning.

The intended independent checks are:

| Case | Owner verification requirement |
| --- | --- |
| S01–S02 | Authenticate as each environment's reporting role; verify all three identity values. Attempt the opposite Gym database and establish that denial specifically results from absent CONNECT, not bad authentication or an unavailable database. |
| S03–S05 | Use known synthetic published rows to check exact results from each approved object. Verify the daily view works while direct progression-table SELECT remains denied. |
| S06–S07 | Check that direct progression SELECT and every Bronze/Silver table SELECT are denied; inspect effective table and column privileges by catalog object identity even without schema USAGE. |
| S08–S10 | In ordinary read-write transactions against isolated synthetic data, use valid INSERT, UPDATE, DELETE, TRUNCATE, schema/table creation, existing-object modification and temporary-table creation probes. Use savepoints and always roll back; require SQLSTATE `42501`, not constraint, malformed-statement or read-only-transaction errors. |
| S11–S12 | Verify role creation and assuming the administrator, owner, both runtimes and opposite reporting role are denied. Inspect direct and effective grant options. Check the post-attempt ACL even when an unauthorized GRANT warns rather than raises. |
| S13 | Independently compare exact direct and effective pipeline and Gold runtime permissions before and after setup, including grantors and grant options. |
| S14 | In the isolated test environment, snapshot complete synthetic rows, definitions, object identities, owners, role attributes and normalized ACLs; repeat reporting setup and compare every snapshot, not just counts. |
| S15 | In separate rolled-back administrator probes, introduce unauthorized object and column grants, membership, cross-environment access, missing grants and partial installation. Confirm validators reject each and independently confirm exact restoration of the starting state. |
| S16 | In a controlled test environment, run the existing Bronze, Silver and Gold setup validators before and after correct installation; independently compare the full starting and ending synthetic contents and permissions. |
| S17 | Run offline pytest with all PostgreSQL integration opt-ins set to `0`; confirm no database connections, credential reads or provisioning occur. |
| S18 | Force a controlled setup failure in the isolated test environment; independently verify rollback left no partial role or ACL changes. |

Capture commands, SQLSTATEs and safe aggregate results without recording passwords, private records, identifiers or raw connection details. A missing inventory, uncertain commit or failed rollback is a stop condition; preserve evidence and investigate rather than repeating cleanup or setup blindly.

### Proposed administrator comparison and drift campaign (S13–S16, S18)

These procedures are **not execution evidence**. Obtain separate approval and use an isolated PostgreSQL 18 test instance containing only inventoried synthetic data. Verify the endpoint really is that instance, stop other writers and keep them stopped through all comparisons. For the recorded campaign, the owner explicitly approved using logically separated test and development databases on one shared PostgreSQL instance instead of provisioning a separate instance. That trade-off does not establish physical isolation, and cluster-wide roles and ACLs require care; use a separate instance for this proposed reproduction unless the owner separately approves an alternative. Do not run setup, drift, role or DDL probes in development. Use the administrator's interactive password prompt, never a password in a command, environment variable, file or log. Set `PSQL` and `repo_root` as above and set `PG_DUMP` to the PostgreSQL 18 `pg_dump.exe`. Create a fresh local snapshot directory outside the repository, inspect and restrict its Windows ACL as in the [local setup guide](local-postgresql-setup.md), and set `SNAP_DIR` to its path. These artifacts contain complete synthetic rows and security metadata; keep them protected and never publish them. Do not snapshot development rows or private data.

1. Before every capture or probe, connect interactively to the isolated `gym_v2_test` and require `current_database() = 'gym_v2_test'`, `session_user = current_user = 'postgres'`, PostgreSQL major version 18, `inet_server_addr()` equal to `127.0.0.1` or `::1`, and port 5432. Independently establish that this endpoint belongs to the isolated test instance; the database name alone is not proof. Stop on any mismatch. Use `SET lock_timeout = '5s'; SET statement_timeout = '30s';` in interactive sessions.
2. Save the following as `snapshot.sql` in the protected directory. It records all application table rows as sorted complete JSON values, object identities and owners, role attributes and membership, direct database/schema/relation/column ACLs with grantors and grant options, and effective privileges for both test runtimes. The database catalog query covers both managed databases; the other queries cover all non-system schemas in this test database, not just the three application schemas. The output can contain synthetic identifiers; do not display or share it.

```sql
\set ON_ERROR_STOP on
\pset tuples_only on
\pset format unaligned
SET statement_timeout = '30s';
DO $$ BEGIN
  IF current_database() <> 'gym_v2_test' OR session_user <> 'postgres'
     OR current_user <> 'postgres'
     OR current_setting('server_version_num')::integer / 10000 <> 18
     OR inet_server_addr() IS NULL
     OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
     OR inet_server_port() IS DISTINCT FROM 5432 THEN
    RAISE EXCEPTION 'Unexpected test connection';
  END IF;
END $$;
SELECT format('SELECT %L, COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), ''[]''::jsonb) FROM %I.%I AS t;',
              n.nspname || '.' || c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname IN ('bronze', 'silver', 'gold') AND c.relkind IN ('r', 'p')
ORDER BY n.nspname, c.relname
\gexec
SELECT 'objects', n.nspname, c.relname, c.oid, c.relkind, pg_get_userbyid(c.relowner)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
ORDER BY n.nspname, c.relname, c.oid;
SELECT 'schemas', oid, nspname, pg_get_userbyid(nspowner)
FROM pg_namespace WHERE nspname NOT LIKE 'pg\_%' ESCAPE '\' AND nspname <> 'information_schema'
ORDER BY nspname;
SELECT 'constraints', c.oid, n.nspname, r.relname, c.conname, pg_get_constraintdef(c.oid)
FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
JOIN pg_namespace n ON n.oid = r.relnamespace
WHERE n.nspname IN ('bronze', 'silver', 'gold') ORDER BY n.nspname, r.relname, c.conname;
SELECT 'roles', oid, rolname, rolsuper, rolinherit, rolcreaterole, rolcreatedb,
       rolcanlogin, rolreplication, rolbypassrls, rolconnlimit, rolvaliduntil, rolconfig
FROM pg_roles ORDER BY oid;
SELECT 'memberships', roleid, member, grantor, admin_option, inherit_option, set_option
FROM pg_auth_members ORDER BY roleid, member, grantor;
SELECT 'default_acl', d.defaclrole, d.defaclnamespace, d.defaclobjtype,
       a.grantor, a.grantee, a.privilege_type, a.is_grantable
FROM pg_default_acl d CROSS JOIN LATERAL aclexplode(d.defaclacl) a ORDER BY 2,3,4,5,6,7,8;
SELECT 'database_acl', d.datname, a.grantor, a.grantee, a.privilege_type, a.is_grantable
FROM pg_database d CROSS JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a
WHERE d.datname IN ('gym_v2_dev', 'gym_v2_test') ORDER BY 2,3,4,5,6;
SELECT 'schema_acl', n.nspname, a.grantor, a.grantee, a.privilege_type, a.is_grantable
FROM pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
ORDER BY 2,3,4,5,6;
SELECT 'relation_acl', n.nspname, c.relname, a.grantor, a.grantee, a.privilege_type, a.is_grantable
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) a
WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r','p','v','m','f') ORDER BY 2,3,4,5,6,7;
SELECT 'column_acl', n.nspname, c.relname, col.attname, a.grantor, a.grantee, a.privilege_type, a.is_grantable
FROM pg_attribute col JOIN pg_class c ON c.oid = col.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL aclexplode(col.attacl) a
WHERE n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
  AND col.attnum > 0 AND NOT col.attisdropped ORDER BY 2,3,4,5,6,7,8;
SELECT 'effective_database', r.rolname, d.datname, p.priv,
       has_database_privilege(r.oid, d.oid, p.priv)
FROM pg_roles r CROSS JOIN pg_database d
CROSS JOIN (VALUES ('CONNECT'), ('CREATE'), ('TEMPORARY'), ('CONNECT WITH GRANT OPTION'),
                   ('CREATE WITH GRANT OPTION'), ('TEMPORARY WITH GRANT OPTION')) p(priv)
WHERE r.rolname IN ('gym_v2_test_runtime', 'gym_v2_test_gold_runtime')
  AND d.datname IN ('gym_v2_dev', 'gym_v2_test') ORDER BY 2,3,4;
SELECT 'effective_schema', r.rolname, n.nspname, p.priv, has_schema_privilege(r.oid, n.oid, p.priv)
FROM pg_roles r CROSS JOIN pg_namespace n
CROSS JOIN (VALUES ('USAGE'), ('CREATE'), ('USAGE WITH GRANT OPTION'), ('CREATE WITH GRANT OPTION')) p(priv)
WHERE r.rolname IN ('gym_v2_test_runtime', 'gym_v2_test_gold_runtime')
  AND n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema' ORDER BY 2,3,4;
SELECT 'effective_relation', r.rolname, n.nspname, c.relname, p.priv,
       has_table_privilege(r.oid, c.oid, p.priv)
FROM pg_roles r CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('DELETE'), ('TRUNCATE'), ('REFERENCES'), ('TRIGGER'), ('MAINTAIN'),
                   ('SELECT WITH GRANT OPTION'), ('INSERT WITH GRANT OPTION'), ('UPDATE WITH GRANT OPTION'),
                   ('DELETE WITH GRANT OPTION'), ('TRUNCATE WITH GRANT OPTION'),
                   ('REFERENCES WITH GRANT OPTION'), ('TRIGGER WITH GRANT OPTION'), ('MAINTAIN WITH GRANT OPTION')) p(priv)
WHERE r.rolname IN ('gym_v2_test_runtime', 'gym_v2_test_gold_runtime')
  AND n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r','p','v','m','f') ORDER BY 2,3,4,5;
SELECT 'effective_column', r.rolname, n.nspname, c.relname, col.attname, p.priv,
       has_column_privilege(r.oid, c.oid, col.attnum, p.priv)
FROM pg_roles r CROSS JOIN pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute col ON col.attrelid = c.oid
CROSS JOIN (VALUES ('SELECT'), ('INSERT'), ('UPDATE'), ('REFERENCES'),
                   ('SELECT WITH GRANT OPTION'), ('INSERT WITH GRANT OPTION'),
                   ('UPDATE WITH GRANT OPTION'), ('REFERENCES WITH GRANT OPTION')) p(priv)
WHERE r.rolname IN ('gym_v2_test_runtime', 'gym_v2_test_gold_runtime')
  AND n.nspname NOT LIKE 'pg\_%' ESCAPE '\' AND n.nspname <> 'information_schema'
  AND c.relkind IN ('r','p','v','m','f') AND col.attnum > 0 AND NOT col.attisdropped
ORDER BY 2,3,4,5,6;
```

3. Capture the baseline with a fresh administrator connection and a schema-only dump (both prompt interactively). Verify both commands succeeded; a partial file is not evidence. The dump supplies definitions, constraints, indexes, views, ownership and ACLs. Normalize only `pg_dump`'s random `\restrict` and `\unrestrict` lines; retain every other line. Repeat with a new prefix after each step, using the same client version.

```bash
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1 \
  -f "$SNAP_DIR/snapshot.sql" -o "$SNAP_DIR/before.catalog" || { printf '%s\n' 'Capture failed.' >&2; exit 1; }
"$PG_DUMP" -W -h localhost -p 5432 -U postgres -d gym_v2_test --schema-only \
  --schema=bronze --schema=silver --schema=gold -f "$SNAP_DIR/before.schema.raw" || { printf '%s\n' 'Schema capture failed.' >&2; exit 1; }
sed '/^\\restrict /d; /^\\unrestrict /d' "$SNAP_DIR/before.schema.raw" > "$SNAP_DIR/before.schema" || exit 1
```

Capture again independently as `after.catalog` and `after.schema` and run `cmp -s "$SNAP_DIR/before.catalog" "$SNAP_DIR/after.catalog"` and `cmp -s "$SNAP_DIR/before.schema" "$SNAP_DIR/after.schema"`. Require zero exit status from **both** comparisons. An unequal or failed capture is a stop condition, not proof of a data change or permission to repair. Check that both expected runtime roles and all 12 application tables appear in the baseline; an empty, incomplete or unrepresentative snapshot cannot pass. Do not use counts alone. For S13 compare every runtime direct and effective database, schema, relation and column privilege before and after, including `MAINTAIN`, grant options, membership and default ACLs; for S14 compare every line and the schema dump after a repeated successful reporting setup. For S16, capture before installation, run the existing `001`, `003`, and `006` validators before installation, install reporting as described above, and run the same validators afterwards. A correct installation intentionally adds the reporting role and its approved grants: compare full rows, definitions, identities, owners, original roles and runtime matrices unchanged, then separately inspect the exact authorized reporting ACL additions. Capture a new complete post-install baseline for repeat-setup and drift tests.

For development, verify the pipeline and Gold runtime matrices using separate **read-only catalog queries** before and after any separately authorized installation. Adapt only the connection identity guard and runtime names to the development database and roles, and omit the synthetic row query entirely. Never dump or snapshot actual development rows. Compare direct ACLs, grantors, grant options, memberships and effective database, schema, relation and column privileges; report only safe aggregate results. The test-only procedure above does not by itself establish development results.

For example, start the read-only development check below with a separately verified administrator connection. Save its output only in a protected local artifact if comparison is required; it contains role and object names, but no workout rows. Compare the full direct and effective catalog queries in `snapshot.sql` separately with development runtime names, retaining the same read-only transaction and changing its guard to `gym_v2_dev`.

```bash
"$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_dev -v ON_ERROR_STOP=1 <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';
DO $$ BEGIN
  IF current_database() <> 'gym_v2_dev' OR session_user <> 'postgres'
     OR current_user <> 'postgres'
     OR current_setting('server_version_num')::integer / 10000 <> 18
     OR inet_server_addr() IS NULL
     OR inet_server_addr() NOT IN ('127.0.0.1'::inet, '::1'::inet)
     OR inet_server_port() IS DISTINCT FROM 5432 THEN
    RAISE EXCEPTION 'Unexpected development connection';
  END IF;
END $$;
SELECT current_database(), session_user, current_user;
SELECT r.rolname, d.datname, has_database_privilege(r.oid, d.oid, 'CONNECT') AS can_connect
FROM pg_roles r CROSS JOIN pg_database d
WHERE r.rolname IN ('gym_v2_dev_reporting', 'gym_v2_test_reporting')
  AND d.datname IN ('gym_v2_dev', 'gym_v2_test') ORDER BY 1, 2;
SELECT r.rolname, n.nspname, has_schema_privilege(r.oid, n.oid, 'USAGE') AS can_use,
       has_schema_privilege(r.oid, n.oid, 'CREATE') AS can_create
FROM pg_roles r CROSS JOIN pg_namespace n
WHERE r.rolname IN ('gym_v2_dev_runtime', 'gym_v2_dev_gold_runtime', 'gym_v2_dev_reporting')
  AND n.nspname IN ('bronze', 'silver', 'gold') ORDER BY 1, 2;
ROLLBACK;
SQL
```

For S02 first authenticate each reporting identity to its designated database using `psql -X -W -h localhost -p 5432 -U <reporting-role> -d <designated-database>` and verify all three identity values. Then attempt that same identity and password against the opposite database. Require the server's explicit database CONNECT permission-denied message, together with independently checked absent effective CONNECT. An invalid-password error, a missing database, an unavailable server or an unconfirmed authentication control is not a passing cross-environment denial. Never record the supplied password.

4. For S15 run each drift separately in an administrator session on the isolated test instance. Start `BEGIN;` and set local timeouts; after the identity guard use `SET LOCAL ROLE gym_v2_test_owner` for object grants, then `RESET ROLE`. Representative independent probes are `GRANT SELECT ON gold.exercise_progression TO gym_v2_test_reporting`, `GRANT SELECT (name) ON silver.exercises TO gym_v2_test_reporting`, `GRANT UPDATE ON gold.workout_duration TO gym_v2_test_reporting`, and `REVOKE SELECT ON gold.publication_state FROM gym_v2_test_reporting`. For a membership probe use `GRANT gym_v2_test_runtime TO gym_v2_test_reporting` as administrator; for cross-environment drift use `GRANT CONNECT ON DATABASE gym_v2_dev TO gym_v2_test_reporting`. Include a missing schema USAGE or another missing required object grant as a distinct partial-installation probe. Verify the starting state and the chosen column exist before a probe; do not substitute a malformed command for security evidence.

   In the **same transaction**, include the affected standalone validator, for example `\i 'sql/006_gold_schema.sql'` from the verified repository root. Use `001` for Bronze or cross-environment changes, `003` for Silver, and `006` for Gold; exercise each validator whose checks are relevant. The validator must reject the deliberate drift, not fail for an unrelated reason. Its `ON_ERROR_STOP` exits `psql` on an error, and disconnect rolls back the open transaction. If it unexpectedly succeeds, issue `ROLLBACK;` immediately and mark the probe failed. Never use `009` inside this transaction: its own `COMMIT` could commit the probe. Independently reconnect and recapture the complete baseline after **each** probe; require exact restoration before continuing. If rollback or comparison is uncertain, stop and investigate rather than issuing blind revokes.

5. For S18 use a separate, approved isolated test instance with the complete M1 installation and an absent test reporting role. First capture the complete baseline, independently establish that the endpoint is the isolated instance, and verify role absence and no reporting grants. Immediately before injection run the guarded `snapshot.sql` capture again against the same host, port and database and compare it with that baseline; stop on failure or any mismatch. To inject failure **after** the setup's grants but before its commit, run the unchanged setup text through the following stream from the SQL directory. Verify the one exact `COMMIT;` line first; the `\ir` paths then resolve within that directory. The division-by-zero must fail and psql must exit nonzero, causing its open transaction to roll back on disconnect. If the script changes, the marker count is not exactly one, or failure occurs earlier, stop; this is not S18 evidence.

```bash
test "$(tr -d '\r' < "$repo_root/sql/009_reporting_permissions.sql" | grep -c '^COMMIT;$')" -eq 1 || exit 1
(set -o pipefail; cd "$repo_root/sql" && sed 's/\r$//; s/^COMMIT;$/SELECT 1\/0;/' 009_reporting_permissions.sql | \
  "$PSQL" -X -W -h localhost -p 5432 -U postgres -d gym_v2_test -v ON_ERROR_STOP=1)
```

Independently reconnect and require the test reporting role still absent and both complete snapshots identical to the pre-probe baseline. A nonzero status alone does not prove that the injected statement was reached; inspect the protected, local diagnostic and confirm the division-by-zero failure. Do not publish diagnostics containing identities or local paths. If the result is uncertain, stop for owner investigation. Record only safe pass/fail outcomes and retain protected artifacts according to the owner's cleanup policy.

### Synthetic cleanup safeguards

Use the [Gold guide's inventory-scoped cleanup](gold-publication.md#owner-only-synthetic-cleanup), including its identity and lineage guards, only after separate authorization. The owner observed Windows carriage returns corrupting UUID parameters during the reporting campaign. The corrected procedure emits validated UUID groups as binary ASCII and removes carriage returns before parsing the shell array; it must reject failed validation and unexpected output without printing identifiers. Preserve the fresh inventory until independent post-commit checks succeed.

Inside the existing guarded cleanup transaction, after its scoped deletions and **before** `COMMIT`, assert that every one of the twelve synthetic test tables is empty. The existing transaction's test-database and inventory guards must already have succeeded; this additional assertion does not replace them:

```sql
DO $empty$
BEGIN
  IF EXISTS (SELECT 1 FROM bronze.ingestion_runs)
     OR EXISTS (SELECT 1 FROM bronze.source_records)
     OR EXISTS (SELECT 1 FROM silver.exercises)
     OR EXISTS (SELECT 1 FROM silver.workout_sessions)
     OR EXISTS (SELECT 1 FROM silver.exercise_entries)
     OR EXISTS (SELECT 1 FROM silver.measurement_versions)
     OR EXISTS (SELECT 1 FROM silver.relationship_history)
     OR EXISTS (SELECT 1 FROM silver.validation_issues)
     OR EXISTS (SELECT 1 FROM silver.processed_runs)
     OR EXISTS (SELECT 1 FROM gold.exercise_progression)
     OR EXISTS (SELECT 1 FROM gold.workout_duration)
     OR EXISTS (SELECT 1 FROM gold.publication_state) THEN
    RAISE EXCEPTION 'Synthetic cleanup did not empty all test tables';
  END IF;
END;
$empty$;
```

A failed assertion must abort the transaction. After a successful commit, independently verify cleanup on a separate connection as described in the Gold guide; the pre-commit assertion alone is not post-commit evidence.

## Lead Engineer execution evidence

The following results were supplied by the Lead Engineer; they are not claims that this documentation update reran the operations. Test and development databases shared one PostgreSQL instance with explicit Lead Engineer approval. The initial test preflight found the six existing M1 roles, expected environment boundaries, absent reporting roles and all twelve test tables empty. A deliberately injected failure reached SQLSTATE `22012` before commit and exited with code 3; independent before-and-after catalog and schema snapshots matched. Test provisioning then committed. An independent catalog comparison found exactly one new reporting role and five approved grants, without other captured differences. The owner configured its password interactively and authenticated successfully.

These were **four separate** reporting-security executions, each exiting with code 0:

| Execution | Owner-reported result |
| --- | --- |
| Read-only campaign | 16 passed, 24 skipped in 1.89 seconds |
| Write and escalation campaign | 38 passed, 2 skipped in 3.45 seconds |
| Synthetic reporting campaign | 1 passed, 39 deselected in 1.35 seconds |
| Previously skipped opposite-role assumption probe | 1 passed, 39 deselected in 0.67 seconds |

An independent post-security catalog comparison found captured state preserved after the initial security campaign. A complete independent catalog comparison after the final opposite-role probe was not supplied. The two write-campaign skips were the synthetic reporting test and the opposite-role assumption probe. Both subsequently passed in separate executions. Synthetic output was 60 kg × 8 reps for daily progression, a VALID duration of 300 seconds, and the correct synthetic source run in publication state; direct SELECT on the underlying progression table was denied.

Repeated reporting setup committed and preserved complete captured synthetic rows, object identities, catalog permissions and normalized application definitions. Six controlled test-environment drifts were rejected: unauthorized progression SELECT, Silver column SELECT, Gold UPDATE and runtime role membership, and missing publication-state SELECT and Gold schema USAGE. Independent catalog comparisons matched after each probe, and the final schema comparison matched. Bronze, Silver and Gold validators succeeded before and after the correct reporting grants. A deliberate administrator grant of cross-environment CONNECT was not tested.

The synthetic inventory contained one run, two exercise entries, one session and one exercise. The first cleanup failed during UUID conversion because Windows carriage returns reached parameters; independent comparison confirmed captured state was unchanged. Binary output and carriage-return removal corrected the transfer. The guarded transaction confirmed all twelve tables empty before commit, and cleanup committed successfully; the independent post-commit catalog matched the provisioned empty-test baseline.

For development, the owner captured a read-only catalog baseline, created a protected custom-format backup, successfully listed its archive and verified its SHA-256 checksum. Provisioning committed and an independent catalog comparison found exactly one new reporting role and five approved grants, without other captured differences. The password was configured interactively and authentication succeeded. Read-only effective-permission checks across all 13 application relations found three approved objects readable, ten restricted objects unreadable, and no application-table modification privileges. Both reporting roles were denied access to the opposite Gym database; the test-to-development probe checked CONNECT denial, while the development-to-test attempt explicitly reported that the user did not have CONNECT privilege, with exit code 2. The test role was denied assumption of the development reporting role. Test mutation probes do not establish development mutation results.

Power BI Desktop connected locally on port 5432 using the development reporting login, Import mode and an owner-approved unencrypted local connection. The Navigator displayed exactly the three approved Gold objects, and all three objects and their fields appeared in the imported model with relationship columns excluded. The owner confirmed saving the PBIX under the Git-ignored private data directory. This local connection required no Power BI Service account, cloud publication or subscription. Dashboard visuals, calculations, analytical acceptance and refresh remain unverified.

The offline regression was **869 passed, 259 skipped in 4.01 seconds** with all database integration opt-ins disabled. No system-call-level audit was performed, so that result alone does not independently prove absence of credential-file reads or network activity.

| Cases | Evidence status |
| --- | --- |
| S01 | Verified: both reporting identities authenticated to their designated databases. |
| S02 | Verified: both opposite-database connections were denied because CONNECT privilege was absent. |
| S03–S05 | Verified for the documented synthetic reporting values and publication state. |
| S06–S07 | Verified within the recorded test checks and the read-only development permission matrix. |
| S08–S12 | Verified within the test scope: rollback-protected security probes passed, and both skipped tests subsequently passed in separate executions. |
| S13 | Verified within the provisioning scope: captured runtime permissions remained unchanged in both environments. A complete independent comparison after the final opposite-role probe was not performed. |
| S14 | Verified for the repeated test setup and the captured synthetic rows, definitions, identities and permissions. |
| S15 | Partially verified: six listed drifts were rejected and independently restored; deliberate cross-environment CONNECT drift was not tested. |
| S16 | Verified for the test validators before and after correct grants and the captured test comparisons. |
| S17 | Partially verified: the offline suite passed with integration opt-ins disabled; credential and network access were not audited at the system-call level. |
| S18 | Verified for the injected pre-commit SQLSTATE `22012` and independently compared snapshots. |

The new development backup has not been restored, and development workout rows were not compared exactly before and after provisioning. Second-machine reproduction, physical instance isolation, cluster-wide isolation beyond the managed databases, and a complete post-change run of every existing M1 database integration test remain unverified. No dashboard, refresh or automation acceptance is implied by successful import.

## Troubleshooting and limits

- **Connection or authentication failure:** verify service readiness, database and role identity, protected password-file matching or interactive password, and loopback configuration. Do not copy credentials into a command or broaden permissions.
- **Preflight, lock timeout or ACL rejection:** stop concurrent writers and compare exact object definitions, role attributes, memberships, grantors, grant options, column ACLs, PUBLIC privileges and both Gym database ACLs. Do not revoke or grant privileges merely to make validation pass.
- **Uncertain transaction outcome:** do not assume success or rollback. Using an independently verified administrator connection, inspect role existence, both database privileges and the complete expected object ACLs before owner-directed recovery.
- **Cleanup:** use only an owner-approved, inventory-scoped synthetic cleanup and independently verify it after commit. Never apply test cleanup to development data.

Second-machine reproduction remains unverified. The verified local Power BI connection and import do not verify a dashboard, establish production readiness, or authorize scheduling or cloud publication. PostgreSQL [privilege documentation](https://www.postgresql.org/docs/18/ddl-priv.html) describes database, schema, table and grant-option behavior.
