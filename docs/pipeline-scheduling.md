# Daily pipeline scheduling

The Windows Task Scheduler configuration and local execution lock coordinate the existing orchestrator. A development launcher supplies user-scoped encrypted authentication and attempts a local alert on startup failure; the orchestrator handles its own operational logging and notifications. These components do not refresh Power BI or recover transactions automatically. Proposed procedures are separate from the owner-executed synthetic verification recorded below.

## Lock and exit codes

After argument validation, both manual and scheduled invocations acquire the same nonblocking one-byte Windows lock at `data/private/locks/pipeline.lock`, before initializing operational logging or touching pipeline inputs. Both supported environments share this lock. The open handle remains held through terminal logging and is closed on completion, failure or interruption; Windows releases it after process termination. The file remains on disk, and its existence alone does not mean an execution is active. Do not delete or replace it while executions are possible.

The lock is local to one machine and one checkout. It cannot coordinate other machines, other checkouts, or processes that bypass the orchestrator. Protect the repository's private directories and lock file with appropriate Windows ACLs; another unrestricted process under the same account can undermine filesystem safeguards. Symbolic links, junctions, nonregular files and multiply linked lock files are rejected. The existing `/data/private/` rule excludes the lock file from Git. There is no unlocked fallback on unsupported platforms.

| Exit code | Meaning |
| --- | --- |
| 0 | All required stages completed successfully. |
| 1 | Pipeline, logging or lock initialization/release failed. |
| 2 | Arguments or authorization were invalid. |
| 3 | Another execution held the lock; no shared operational log was opened. |
| 130 | Execution was interrupted. |

## Prerequisites and preview

Use Windows with the existing project virtual environment, a fixed UTC+08:00 Windows time zone, and the local database and authentication prerequisites described in the [orchestration guide](pipeline-orchestration.md). The configuration script checks that the local time zone has a UTC+08:00 base offset and does not support daylight saving; it refuses other zones. Task Scheduler uses local wall time, so recheck the Windows time zone after any system change: the task itself cannot guarantee Philippine time if the system zone later changes. Keep the computer available and the authorized user logged in; the task runs only in an interactive session and with limited privileges.

Configure necessary user authentication securely without embedding credentials in the task. Development requires the approved private Notion configuration, the DPAPI credential described below and existing database authentication. Scheduled synthetic verification uses the test database only and needs the protected `GYM_V2_ORCHESTRATION_INVENTORY` path and test authentication available to the scheduled user's process. Task Scheduler's environment may differ from an open shell; verify the environment in an isolated synthetic campaign without printing secrets. Do not assume a variable set only in a terminal will be inherited.

From the verified repository root, preview the synthetic definition without registration or activation:

```powershell
& .\scripts\configure_pipeline_task.ps1 -Environment synthetic-test
```

For a development preview, supply a fully qualified local drive path to `-ConfigPath`, such as a fictional `C:\Example Folder\config.json`. Drive-relative, root-relative, UNC network and device paths are rejected. The repository, project Python and development configuration must use supported local fixed-drive storage. Windows PowerShell's `Get-CimInstance` queries `Win32_LogicalDisk` for each path's drive letter; only an unambiguous matching disk with `DriveType = 3` (fixed) is accepted. Mapped network, removable, optical, RAM and unknown drives are rejected, as are missing classifications and inspection failures. Errors do not disclose the configuration path or storage-query details. Valid absolute paths containing spaces remain supported.

The script validates the executables, time zone, account and any existing task owner without printing the configuration path. It constructs a daily 06:00 trigger, `StartWhenAvailable`, `IgnoreNew`, interactive current-user logon and limited privileges. Synthetic task `GymDataPipelineV2` retains its direct absolute project-Python action with `-B -m scripts.run_pipeline`. Development task `GymDataPipelineV2-Development` instead invokes the absolute Windows PowerShell executable with `-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File` and `scripts/run_scheduled_pipeline.ps1`, passing only the configuration path. Both use the repository root as working directory. The launcher invokes the virtual environment's Python directly with the approved development arguments. Neither task stores a token. The development action uses a process-scoped RemoteSigned policy without changing persistent Windows policies. The task has no execution time limit, is allowed to start on battery and is not stopped merely because battery power is in use. Existing tasks are never replaced. The owner's existing PowerShell execution policy must permit the trusted launcher; signing or approval must follow that policy. These utilities never change persistent execution policies.

Permanent registration and activation require separate explicit owner approval. After approval for registration, the owner may run the same script with `-Register -OwnerApproved`, the chosen `-Environment` and, for development, a fully qualified local `-ConfigPath`. Registration creates the environment's separate named task in the Task Scheduler root **disabled**. Development registration leaves the existing disabled `GymDataPipelineV2` synthetic task untouched. The script neither enables nor starts a task and does not overwrite an existing task. Inspect its action, principal, trigger, disabled state and settings before any activation. Only after separate approval for activation may the owner enable the exact task. Live execution requires separate owner approval. Do not register a development task merely to preview it.

## Scheduled development authentication

As the same Windows account that will own the development task, initialize the credential explicitly from the verified repository root:

```powershell
& .\scripts\run_scheduled_pipeline.ps1 -InitializeCredential
```

This mode prompts with `Read-Host -AsSecureString` and never starts Python or the pipeline. It saves only Windows current-user DPAPI ciphertext at `data/private/scheduled-notion-token.dpapi`, covered by the existing private-directory Git exclusion. There is no plaintext credential file, key argument or user/machine-level token environment variable. An existing file is refused before prompting unless the owner explicitly adds `-RotateCredential` to `-InitializeCredential`. Rotation prepares a new encrypted file with restrictive permissions and replaces the existing credential only after the write is flushed.

The repository and `data` directory must have trusted ownership and no write grants to accounts other than the current user, SYSTEM and Administrators. The existing `data/private` directory and credential file must additionally have inheritance disabled, only those trusted accounts granted access, and usable Full Control for the current account. Child inheritance on the private directory may remain enabled for trusted accounts. The launcher validates these ACLs; it does not silently change existing directory permissions. Inspect and provision permissions deliberately using the [local credential protection procedure](local-postgresql-setup.md). Linked files, junctions, redirected paths, missing directories, unsafe ACLs and unsupported storage are rejected. Newly encrypted files receive a protected ACL at creation. Do not loosen permissions to bypass a failure or inspect unrelated private files.

Scheduled execution removes any inherited `NOTION_TOKEN`, decrypts only this credential under the current Windows account, and supplies the token to the launcher process and its direct Python child. The task contains no secret. The launcher clears its token environment entry and the prepared child environment, zeroes the unmanaged credential buffer and disposes the secure string after execution. Windows DPAPI is account/profile dependent; do not assume ciphertext works on another account or machine. Unrestricted processes under the same account can still inspect process memory or decrypt the file. Managed plaintext strings cannot be guaranteed to have been erased from memory.

The launcher propagates Python's original exit code. Before Python starts, a missing, corrupt, inaccessible or undecryptable credential produces a fixed diagnostic and exit code `2`, with no inherited-token fallback. When the trusted Python executable is available, it attempts the existing sanitized operational-failure notification through a separate child bounded to 12 seconds; notification failure cannot change the launcher result. These failures occur before the orchestrator starts and therefore cannot create orchestrator log events. If PowerShell policy prevents loading the launcher itself, neither its diagnostic nor its notification can run. Inspect Task Scheduler's result and the approved initialization and permission prerequisites without printing secrets. Notification delivery still depends on the interactive session and Windows settings.

Credential initialization and development task registration are separate owner actions. Neither implies authorization to activate the task or execute the live pipeline. The targeted tests use fictional tokens in temporary protected directories, real Windows DPAPI encryption/decryption, mocked unsafe ACL variants, mocked Python children and mocked task registration; they do not create a real scheduled credential or modify Task Scheduler. The Issue #42 launcher and scheduling suite reported **59 passed in 41.41 seconds**, with all seven database opt-ins disabled. The final offline regression and subsequent owner-executed verification are recorded below. Notification delivery from a failure before Python startup remains unverified.

## Proposed synthetic verification

Use the [isolated synthetic campaign](pipeline-orchestration.md#proposed-integration-campaign-and-cleanup), its fresh protected inventory and initially empty test database. Obtain separate approval before registering a synthetic task. Set up its required user environment and test authentication without exposing values. After owner-controlled disabled registration, inspect the action, principal, trigger, disabled state and settings in Task Scheduler. Verify that it invokes only `synthetic-test --allow-test-write`, uses the intended working directory, and cannot fall back to live extraction. Obtain separate owner approval before enabling or triggering verification.

For an approved isolated overlap check, hold the application lock with a synthetic execution, invoke a second manual or scheduled run, and verify the second returns 3 without appending to shared logs. For an approved missed-trigger check, arrange a controlled missed 06:00 trigger while the user session is unavailable, then observe whether Windows starts the task once the logged-in session and other conditions permit. `StartWhenAvailable` is subject to Windows Task Scheduler conditions and is not a promise of execution at an exact recovery time. Verify that `IgnoreNew` also prevents duplicate scheduled instances. Do not use real workout data for these checks.

Inspect Task Scheduler History and `LastTaskResult` for the named task; distinguish scheduler launch or account failures from the process exit codes above. Correlate operational logs with the relevant execution and inspect the database only under separate authorization. After a failure, investigate upstream commits and uncertain outcomes using the [orchestration and recovery guide](pipeline-orchestration.md#summary-failures-and-recovery); do not blindly restart. A manual rerun uses the same lock and requires the same explicit authorization. Follow the guarded inventory-based cleanup procedure after the synthetic campaign and independently verify cleanup.

Only the owner may disable or remove the named task, after confirming its identity and ownership. In Task Scheduler, select the exact task, choose **Disable**, and later **Delete** only when appropriate. Do not affect other tasks. The task requires the user to be logged in; it is not an unattended service, and power state, machine availability, credentials, local time-zone changes and Task Scheduler policy can prevent or delay execution.

## Recorded owner verification

On December 23, 2026, Philippine time, the Lead Engineer verified the actual Windows preview and successfully registered the main synthetic task disabled. The current account, limited interactive privileges, exact virtual-environment executable and working directory were verified, as were the daily 06:00 UTC+08:00 trigger, `StartWhenAvailable` and `IgnoreNew`. Independent terminal authentication and inventory readiness checks passed.

An owner-executed on-demand Task Scheduler launch of the synthetic pipeline at 09:25:25 returned scheduler exit code 0. The single inventoried execution produced three Bronze source observations, one Silver measurement version and zero validation issues. Its fictional input had Set 1 at 60.5 kg with missing reps, Set 2 with missing weight and 8 reps, and Set 3 at 72.5 kg and 4 reps retained for history. Gold correctly excluded the incomplete pairs: zero progression rows, one duration row and publication counts `(1, 0, 1)`. The publication matched the inventoried run. All 12 operational events were correctly ordered, all five stages succeeded, and the operational exit code was 0; execution took 1.154157 seconds.

A separate isolated temporary task ran a harmless Python verification process, not the pipeline:

- An automatic trigger scheduled for 09:37:51 started the process at 09:37:52 and finished at 09:38:37. An overlapping execution was requested while it ran; exactly one process started and completed. Its intentional exit code 17 propagated correctly.
- A missed trigger scheduled for 09:44:41 was tested with a controlled sleep and resume. Scheduler reported execution at 09:55:10; the process ran from 09:55:12 to 09:55:57. The scheduler-reported catch-up delay was 10 minutes 29 seconds.
- The temporary task and five temporary files were removed.

Guarded inventory-based cleanup committed successfully, and independent checks through the restricted runtime accounts confirmed all 12 persisted test tables empty. Campaign-specific environment variables were removed; the inventory was retained and authentication preserved. The main synthetic task remains registered and disabled.

Separately, the focused offline corrections suite reported **49 passed, 1 skipped**, and the full offline regression reported **1,101 passed, 262 skipped**. Real Windows symlink creation was unavailable. PowerShell syntax and availability of the disabled-task setting passed verification. These offline results are distinct from the owner-executed scheduler checks.

The original pipeline task's automatic 06:00 execution remains unobserved; automatic triggering, overlap and catch-up were verified with the isolated temporary task. No live Notion scheduling or development task activation was performed during the December 23 campaign. A logged-in user and an available machine remain prerequisites, and the lock covers one machine and checkout. The December 23 verification predates Issue #42's fixed-drive validation; that hardening was initially verified using mocked drive classifications; subsequent Windows verification is recorded below. Power BI requires manual refresh; local notification attempts are described in the [orchestration guide](pipeline-orchestration.md).

## Recorded Issue #42 owner verification

On December 27, 2026, Philippine time, actual Windows fixed-drive previews passed for both environments. A protected development archive was created, its catalog was inspected and its SHA-256 checksum verified. Restoration of this particular archive was not performed.

A controlled live pipeline execution completed all five stages with exit code 0. Independent read-only checks verified exactly one new Bronze run, processing of all Bronze runs, preservation of existing Bronze observations and Silver history, and Gold publication lineage. The owner reported a successful manual Desktop refresh including recent workouts.

The Notion credential was initialized using current-user Windows DPAPI. Repository permissions were hardened with owner approval after three unexpected write grants were identified. The original permission configuration was retained privately for rollback. The private directory remained protected, and credential decryption was verified without displaying its contents.

The development task was registered separately, inspected while disabled and enabled with explicit owner approval at 05:53 Philippine time. The original synthetic task remained disabled. The development task uses the daily 06:00 trigger, limited interactive privileges, StartWhenAvailable and IgnoreNew. The process-scoped RemoteSigned setting was verified without changing persistent execution policies.

The automatic trigger occurred at 06:00. The first execution ended during extraction with Windows status 0xC000013A. An on-demand retry at 06:06 was also interrupted; the owner reported pressing Ctrl+C, and the operational log recorded an interrupted execution with exit code 130 despite the scheduler reporting 0. Read-only checks confirmed neither interrupted attempt committed a new Bronze run, no pending runs remained and the preceding Gold publication was preserved.

A separately authorized on-demand retry was requested at 06:12. The scheduler reported exit code 0, and independent checks confirmed all 12 operational events in order, terminal pipeline exit code 0, exactly one committed Bronze run, source observation counts matching the manifest, no pending Bronze runs and one Gold publication with matching lineage at 2026-12-26 22:13:58 UTC. A native Windows notification about retained incomplete execution history was visibly observed.

The final offline regression reported **1,158 passed, 262 skipped in 65.16 seconds**, exit code 0, with all seven database opt-ins disabled. The development task remains enabled for daily execution.

### Remaining operational limitations

The successful live scheduled-task execution was initiated on demand. A complete uninterrupted time-triggered development run remains unverified. External console interruption can prevent reliable propagation of the child exit code; inspect the operational logs and database state as well as LastTaskResult. The cause of the first interruption was not independently established.

Power BI requires manual refresh. A logged-in Windows user, available computer and valid authentication remain prerequisites. Automatic transaction recovery, second-machine reproduction and production readiness are not established.

To suspend daily execution, the owner can disable only the exact development task using `Disable-ScheduledTask -TaskName GymDataPipelineV2-Development -TaskPath '\'`. Verify its disabled state, investigate any active execution and reconcile committed data before considering reactivation. The synthetic task and unrelated tasks must remain untouched.
