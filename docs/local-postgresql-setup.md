# Local PostgreSQL setup on Windows

This guide records the local environment for [Issue #14](https://github.com/laurogime/gym-data-pipeline-v2/issues/14), milestone M1 — Manual pipeline. PostgreSQL was approved in [ADR-001](decisions/adr-001-database-selection.md). This setup does not implement ingestion, pipeline tables, transformations, or Python connectivity.

At Issue #14 verification, all 33 pipeline acceptance cases in the [definition of done](definition-of-done.md) were **Not run**. Installation and connection checks are not pipeline acceptance results; see the [current verification record](manual-pipeline-validation.md) for later evidence.

## Recorded evidence: Lead Engineer-executed checks

The Lead Engineer reported the following completed checks. They were not rerun while preparing this documentation, and the commands later in this guide are reproduction instructions rather than retained execution transcripts.

| Area | Recorded result |
| --- | --- |
| Installation | PostgreSQL server and client version **18.7**, service `postgresql-x64-18`, and readiness on port `5432` confirmed. Installed components: PostgreSQL Server, pgAdmin 4, and Command Line Tools. Stack Builder is unnecessary. |
| Administrator | Connection as `postgres` succeeded. |
| Network | `listen_addresses` restricted to `localhost` using `ALTER SYSTEM`, followed by a service restart. Actual listening interfaces verified as `127.0.0.1` and `::1`. |
| Authentication | `password_encryption` is `scram-sha-256`; host authentication rules restrict connections to loopback addresses. |
| Databases | `gym_v2_dev` and `gym_v2_test` created with owner `postgres` and encoding `UTF8`. |
| Runtime roles | `gym_v2_dev_runtime` and `gym_v2_test_runtime` created with `LOGIN`, `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`, `NOREPLICATION`, and `NOBYPASSRLS`; attributes verified. |
| Database permissions | All `PUBLIC` database privileges revoked on both Gym databases. Each runtime role received only `CONNECT` on its corresponding database. Both designated connections succeeded. Cross-environment connections failed specifically because `CONNECT` privileges were absent. |
| Privilege denials | Unauthorized `CREATE ROLE` and `SET ROLE postgres` attempts failed for both runtime roles, as reported by the Lead Engineer. Exact error transcripts were not retained in the review. |
| Credential protection | Credential-file ACL and exclusion by the existing `/data/private/` Git rule verified. |
| Password-file authentication | Both runtime connections succeeded using `PGPASSFILE` without interactive prompts. |
| Private-directory ACL | The directory initially inherited unnecessary Modify permissions. The Lead Engineer approved restricting its ACL; unnecessary inherited permissions were removed. Full Control is now granted only to the current Windows account, SYSTEM, and Administrators, with inheritance enabled for child files and directories. |
| Verification after directory hardening | PostgreSQL password-file permissions were rechecked successfully. Both runtime accounts authenticated successfully through `PGPASSFILE` after the directory permission change. This evidence does not establish individual ACL inspection of other existing private files. |

## Reproduction instructions

These steps describe a fresh Windows installation. They were not executed by the documentation agent. Do not rerun creation or password-changing commands against an existing environment without reviewing its state. Use an elevated PowerShell window where Windows installation or service administration requires it; SQL administration uses the `postgres` account.

### 1. Install and locate the tools

Use the installer linked from the [official PostgreSQL Windows download page](https://www.postgresql.org/download/windows/). The recorded baseline is PostgreSQL **18.7**, not a claim that it is the latest release. Select PostgreSQL Server, pgAdmin 4, and Command Line Tools; skip Stack Builder. Use port `5432` and choose a unique administrator password interactively. Use different passwords for the two runtime accounts later.

In PowerShell, adjust the binary directory if a different installation path was chosen:

```powershell
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
& "$pgBin\psql.exe" --version
Get-Service -Name 'postgresql-x64-18'
& "$pgBin\pg_isready.exe" -h localhost -p 5432
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U postgres -d postgres -W
```

Expected: client version `18.7`, service status `Running`, readiness reporting accepting connections, and an administrator session after entering the password. Readiness alone does not prove successful authentication; see [pg_isready](https://www.postgresql.org/docs/18/app-pg-isready.html).

### 2. Restrict listening and password authentication

In the administrator's interactive psql session:

```sql
SHOW server_version;
SHOW port;
SHOW config_file;
SHOW hba_file;
ALTER SYSTEM SET listen_addresses = 'localhost';
ALTER SYSTEM SET password_encryption = 'scram-sha-256';
```

Keep machine-specific paths local. `ALTER SYSTEM` persists settings in `postgresql.auto.conf`; do not wrap it in a transaction. The listening-address change requires a server restart. See [ALTER SYSTEM](https://www.postgresql.org/docs/18/sql-altersystem.html) and [connection settings](https://www.postgresql.org/docs/18/runtime-config-connection.html).

Using the local `hba_file` path, review the active `pg_hba.conf` and any included files. The ordinary TCP connection rules should be:

```text
host    all    all    127.0.0.1/32    scram-sha-256
host    all    all    ::1/128         scram-sha-256
```

Review any other host rules, including replication or SSL-specific rules: none should permit non-loopback addresses or bypass password authentication. Do not merely append these lines after a broader rule. PostgreSQL uses the first matching rule, and authentication does not itself grant database `CONNECT` permission. See [host authentication](https://www.postgresql.org/docs/18/auth-pg-hba-conf.html).

Exit psql with `\q`, then restart the service in elevated PowerShell:

```powershell
Restart-Service -Name 'postgresql-x64-18'
Get-Service -Name 'postgresql-x64-18'
Get-NetTCPConnection -State Listen -LocalPort 5432 |
    Select-Object LocalAddress, LocalPort, OwningProcess
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U postgres -d postgres -W
```

Expected: `Running`, with listeners only on `127.0.0.1:5432` and `[::1]:5432`, not wildcard or network interfaces. Check that the reported process IDs belong to PostgreSQL using `Get-Process -Id <OwningProcess>`. See Microsoft's [Get-NetTCPConnection documentation](https://learn.microsoft.com/en-us/powershell/module/nettcpip/get-nettcpconnection?view=windowsserver2025-ps).

In the new administrator session:

```sql
SHOW server_version;
SHOW port;
SHOW listen_addresses;
SHOW password_encryption;
SELECT type, address, netmask, auth_method, error
FROM pg_hba_file_rules;
```

Expected: server `18.7`, port `5432`, `localhost`, `scram-sha-256`, and no HBA parsing errors. Inspect every host rule for loopback-only scope and SCRAM authentication. On Windows, HBA edits apply to subsequent connections; the restart above is still required for `listen_addresses`.

### 3. Create the databases and restricted runtime accounts

Run these commands separately in the administrator's interactive psql session, outside a transaction. `template0` provides a clean template for the explicit UTF8 encoding; this is a reproduction choice, not a retained detail of the original installation. See [CREATE DATABASE](https://www.postgresql.org/docs/18/sql-createdatabase.html).

```sql
CREATE DATABASE gym_v2_dev OWNER postgres ENCODING 'UTF8' TEMPLATE template0;
CREATE DATABASE gym_v2_test OWNER postgres ENCODING 'UTF8' TEMPLATE template0;

CREATE ROLE gym_v2_dev_runtime
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE gym_v2_test_runtime
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
```

Create or reset passwords interactively after confirming SCRAM is effective:

```text
\password postgres
\password gym_v2_dev_runtime
\password gym_v2_test_runtime
```

Choose three unique passwords. `\password` avoids putting plaintext passwords into SQL statements or command history. Changing `password_encryption` alone does not convert an existing password verifier; setting the password again uses the current setting. See [psql password handling](https://www.postgresql.org/docs/18/app-psql.html) and [password authentication](https://www.postgresql.org/docs/18/auth-password.html).

Grant only the approved database access:

```sql
REVOKE ALL PRIVILEGES ON DATABASE gym_v2_dev FROM PUBLIC;
REVOKE ALL PRIVILEGES ON DATABASE gym_v2_test FROM PUBLIC;
GRANT CONNECT ON DATABASE gym_v2_dev TO gym_v2_dev_runtime;
GRANT CONNECT ON DATABASE gym_v2_test TO gym_v2_test_runtime;
```

No role memberships or additional database, schema, or table privileges are granted here. Future pipeline permissions require separate approval. Database ownership stays with `postgres`. See [CREATE ROLE](https://www.postgresql.org/docs/18/sql-createrole.html) and [database privileges](https://www.postgresql.org/docs/18/ddl-priv.html).

### 4. Verify attributes and connection boundaries

As administrator, inspect only the intended databases and roles:

```sql
SELECT datname, pg_get_userbyid(datdba) AS owner,
       pg_encoding_to_char(encoding) AS encoding
FROM pg_database
WHERE datname IN ('gym_v2_dev', 'gym_v2_test');

SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
       rolreplication, rolbypassrls
FROM pg_roles
WHERE rolname IN ('gym_v2_dev_runtime', 'gym_v2_test_runtime');

SELECT r.role_name, d.database_name,
       has_database_privilege(r.role_name, d.database_name, 'CONNECT') AS can_connect
FROM (VALUES ('gym_v2_dev_runtime'), ('gym_v2_test_runtime')) AS r(role_name)
CROSS JOIN (VALUES ('gym_v2_dev'), ('gym_v2_test')) AS d(database_name);
```

Expected: both databases owned by `postgres`, encoding `UTF8`; `rolcanlogin` true and all five restricted attributes false. The four connection-permission results must be:

| Role | `gym_v2_dev` | `gym_v2_test` |
| --- | --- | --- |
| `gym_v2_dev_runtime` | true | false |
| `gym_v2_test_runtime` | false | true |

From PowerShell, use each role's own password for both its positive and negative connection checks:

```powershell
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U gym_v2_dev_runtime -d gym_v2_dev -W -c 'SELECT current_user, current_database();'
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_test -W -c 'SELECT current_user, current_database();'
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U gym_v2_dev_runtime -d gym_v2_test -W -c 'SELECT current_user, current_database();'
& "$pgBin\psql.exe" -X -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_dev -W -c 'SELECT current_user, current_database();'
```

Expected: the first two commands succeed and identify the designated role/database. The cross-environment commands fail with a database permission denial specifically indicating absent `CONNECT`, not an incorrect password or an HBA rejection. Check `$LASTEXITCODE` immediately after each command: zero for success, nonzero for the expected denials.

For privilege-denial checks, open an interactive psql session as each runtime role on its designated database. Run the following separately in both sessions:

```sql
BEGIN;
CREATE ROLE gym_v2_permission_probe NOLOGIN;
ROLLBACK;

SET ROLE postgres;
```

Expected: permission errors for both unauthorized operations. The probe name is fictional. Always execute `ROLLBACK` after the role-creation probe: it clears a failed transaction and prevents permanent role creation if the operation unexpectedly succeeds. If either unauthorized operation succeeds, verification fails; roll back the probe transaction if necessary, then stop and investigate. These are reproduction checks; the Lead Engineer reported equivalent denials, but exact original commands and error transcripts were not retained in the review.

### 5. Protect a local password file

The local credential-file location is `data/private/postgresql.pgpass`. It stores **plaintext credentials**. Keep its contents out of Git, screenshots, logs, shared terminals, and documentation. ACLs restrict other accounts; they cannot protect against unrestricted processes running under the same Windows account, or privileged administrators.

In PowerShell, run this section from the verified V2 repository. Resolve the root and inspect `origin` below. Before continuing with file creation, confirm that the root is the intended `gym-data-pipeline-v2` checkout and `origin` is `https://github.com/laurogime/gym-data-pipeline-v2.git`. Stop if either cannot be confirmed.

```powershell
$repoRoot = git rev-parse --show-toplevel
$repoRoot
git -C "$repoRoot" remote get-url origin
$privateDirectory = Join-Path $repoRoot 'data\private'
$passFile = Join-Path $privateDirectory 'postgresql.pgpass'
$currentSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
```

For a fresh setup only, create the directory and an empty file before entering credentials. Do not overwrite an existing credential file:

```powershell
New-Item -ItemType Directory -Path $privateDirectory -Force
New-Item -ItemType File -Path $passFile
icacls "$privateDirectory"
icacls "$passFile"
```

Review the ACLs locally. Preserve explicit access for the current Windows account, SYSTEM, and Administrators before removing inherited access from the file:

```powershell
icacls "$passFile" /grant:r "*${currentSid}:(F)" '*S-1-5-18:(F)' '*S-1-5-32-544:(F)'
icacls "$passFile" /inheritancelevel:r
icacls "$passFile" /remove:g '*S-1-1-0' '*S-1-5-11' '*S-1-5-32-545'
icacls "$passFile"
```

The numeric SIDs identify SYSTEM, Administrators, Everyone, Authenticated Users, and Users, respectively, without depending on Windows display language. `/inheritancelevel:r` removes inherited entries; `/grant:r` replaces explicit grants only for the named accounts. The removal command handles common broad groups; inspect and remove any other unnecessary explicit account using `icacls "$passFile" /remove "<unnecessary-account>"`, replacing the placeholder only after review. Prefix numeric SIDs with `*`, as in the examples. Retain the three approved accounts and confirm effective access is not blocked by a remaining deny entry. Check every command's result; stop on failures. See Microsoft's [icacls reference](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/icacls) and [security identifier reference](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/manage/understand-security-identifiers).

Harden the containing directory too: broad directory Modify rights can allow credential-file replacement. The Lead Engineer approved the following directory-hardening procedure. Inspect its ACL locally, establish the three approved accounts' Full Control entries before removing inherited permissions, and allow those entries to pass to child files and directories:

```powershell
icacls "$privateDirectory"
icacls "$privateDirectory" /grant:r "*${currentSid}:(OI)(CI)(F)" '*S-1-5-18:(OI)(CI)(F)' '*S-1-5-32-544:(OI)(CI)(F)'
icacls "$privateDirectory" /inheritancelevel:r
icacls "$privateDirectory" /remove:g '*S-1-1-0' '*S-1-5-11' '*S-1-5-32-545'
icacls "$privateDirectory"
icacls "$passFile"
```

`(OI)(CI)` makes the directory grants inheritable by child files and directories. Disabling inheritance from the directory's parent does not disable that propagation. Expected: the directory ACL contains only Full Control entries for the current Windows account, SYSTEM, and Administrators, with `(OI)(CI)` flags and no inherited unnecessary entries. Inspect for other unnecessary explicit entries and remove them using `icacls "$privateDirectory" /remove "<unnecessary-account>"` after review. Stop on command failures or unexpected permissions; do not use recursive `/T` or reset other private files' ACLs.

Recheck the password-file ACL after the directory change and **after every save**, because an editor may replace the file and restore inherited access. Child objects with protected ACLs may retain their own permissions; the directory check does not verify every existing private file. After saving the password file, repeat both noninteractive runtime connection checks in section 6 to verify `PGPASSFILE` still works after hardening. Expected: both connections succeed without prompts.

Enter passwords locally using a trusted editor, with one entry per line and no surrounding quotes. These entries are fictional placeholders, not usable credentials:

```text
localhost:5432:gym_v2_dev:gym_v2_dev_runtime:FICTIONAL_DEV_PASSWORD_REPLACE_LOCALLY
localhost:5432:gym_v2_test:gym_v2_test_runtime:FICTIONAL_TEST_PASSWORD_REPLACE_LOCALLY
```

Replace only the password placeholders with the corresponding unique runtime passwords. The administrator password need not be stored in this runtime credential file. Save as UTF-8 without a byte-order mark and recheck with `icacls "$passFile"` without printing the contents.

The format is `hostname:port:database:username:password`; the first matching entry wins. Match the command's hostname exactly: `localhost`, `127.0.0.1`, and `::1` are different entries. Escape a literal colon as `\:` and a literal backslash as `\\` in any field. For example, the fictional password `fake:part\end` becomes `fake\:part\\end`. Avoid wildcard entries. On Windows, libpq does not automatically reject a password file based on its ACL, so successful login is not evidence of secure permissions. See [PostgreSQL password files](https://www.postgresql.org/docs/18/libpq-pgpass.html).

Verify the existing directory-level Git exclusion without displaying or reading the file:

```powershell
git -C "$repoRoot" check-ignore -v --no-index -- data/private/postgresql.pgpass
```

Expected: `.gitignore` matches `/data/private/`. An ignore rule does not remove files already tracked; never stage credentials.

### 6. Verify noninteractive password-file authentication

Use a clean PowerShell session with the earlier path variables. Clear alternative process-level password/service settings without displaying their values, then set `PGPASSFILE` for this session:

```powershell
Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
Remove-Item Env:PGSERVICE -ErrorAction SilentlyContinue
$env:PGPASSFILE = $passFile
& "$pgBin\psql.exe" -X -w -h localhost -p 5432 -U gym_v2_dev_runtime -d gym_v2_dev -c 'SELECT current_user, current_database();'
$LASTEXITCODE
& "$pgBin\psql.exe" -X -w -h localhost -p 5432 -U gym_v2_test_runtime -d gym_v2_test -c 'SELECT current_user, current_database();'
$LASTEXITCODE
```

Expected: both return the corresponding role/database, with exit code `0` and no password prompt. `-w` prohibits prompting; a missing usable password must fail. `-X` skips psql startup files. `PGPASSFILE` points to the local file instead of relying on the default Windows password-file location. These commands do not print or pass passwords on the command line. See [psql connection options](https://www.postgresql.org/docs/18/app-psql.html).

## Troubleshooting

| Symptom | Checks and response |
| --- | --- |
| `psql` is not on PATH | Use the explicit `$pgBin\psql.exe` path above. Confirm Command Line Tools were installed; adjust `$pgBin` to the chosen installation directory. After changing PATH through Windows settings, open a new terminal. |
| Service stopped or readiness fails | Check `Get-Service -Name 'postgresql-x64-18'`. An authorized administrator can run `Start-Service -Name 'postgresql-x64-18'`; inspect local service/server logs if it fails, keeping sensitive details private. |
| Port `5432` already in use | Inspect `Get-NetTCPConnection -State Listen -LocalPort 5432` and its owning process. Resolve the conflicting service deliberately; do not terminate unrelated processes or silently change the recorded port. |
| Password authentication failed | Confirm host, port, role, and the correct unique password. An administrator can reset it with `\password` and update its local password-file entry. Do not switch to `trust` authentication. |
| `-w` reports no password supplied | Check that `PGPASSFILE` points to the intended file, the current account can read it, and hostname/port/database/username match. Check escaping, line format, and absence of a BOM locally; do not print the file. |
| Password-file login fails after an edit | Recheck entry matching and password escaping, then rerun `icacls "$passFile"`. Saving may replace the file or change permissions. |
| Permission denied | Distinguish a Windows file ACL error from PostgreSQL `CONNECT` denial. Cross-environment database denials are expected. Future schema/table operations are outside this setup; do not add broad grants to suppress errors. |
| Console code-page warning | Check the console with `chcp` and psql's client encoding with `\encoding`. Follow the [psql Windows notes](https://www.postgresql.org/docs/18/app-psql.html#APP-PSQL-NOTES-WINDOWS) to choose a console code page and font appropriate to the locale. A display warning alone does not establish connection failure; do not change database encoding to hide it. |

## Limitations and verification boundaries

Development and synthetic-test databases are logically separated **within one PostgreSQL instance**. They share server configuration, service availability, resources, and administrator access. PostgreSQL roles are cluster-wide; the verified `CONNECT` restrictions concern only the two named Gym databases. This guide does not establish access restrictions for `postgres`, templates, or other databases across the cluster.

At Issue #14 verification, reproduction on a second Windows machine, backup restoration, Python connectivity, and pipeline execution had **not been tested**, and all 33 pipeline acceptance cases were **Not run**. The second-machine reproducibility criterion in Issue #14 remains unverified. The recorded privilege-denial results have no retained exact error transcripts. No database setup commands, credential-file inspections, or pipeline acceptance tests were executed while authoring this guide. See the [current verification record](manual-pipeline-validation.md) for subsequent evidence and limits.
