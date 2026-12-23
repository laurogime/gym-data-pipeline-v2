# Daily pipeline scheduling

The Windows Task Scheduler configuration and local execution lock coordinate the existing orchestrator; they do not refresh Power BI, send notifications, or recover transactions automatically. Proposed procedures are separate from the owner-executed synthetic verification recorded below.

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

Configure necessary user authentication securely without embedding credentials in the task. Development requires the approved private Notion configuration, `NOTION_TOKEN` and database authentication. Scheduled synthetic verification uses the test database only and needs the protected `GYM_V2_ORCHESTRATION_INVENTORY` path and test authentication available to the scheduled user's process. Task Scheduler's environment may differ from an open shell; verify the environment in an isolated synthetic campaign without printing secrets. Do not assume a variable set only in a terminal will be inherited.

From the verified repository root, preview the synthetic definition without registration or activation:

```powershell
& .\scripts\configure_pipeline_task.ps1 -Environment synthetic-test
```

For a development preview, supply a fully qualified local drive path to `-ConfigPath`, such as a fictional `C:\Example Folder\config.json`. Drive-relative, root-relative, UNC network and device paths are rejected. The script does not determine whether a drive letter is mapped to a network location; use a confirmed local drive. The script validates the executable, time zone, account and any existing task owner without printing the configuration path. It constructs a daily 06:00 trigger, `StartWhenAvailable`, `IgnoreNew`, interactive current-user logon and limited privileges. The action executes the absolute project Python directly with `-B -m scripts.run_pipeline` and the repository root as working directory. The task has no execution time limit, is allowed to start on battery and is not stopped merely because battery power is in use. Existing tasks are never replaced. Windows execution policy may prevent running a local script; follow the owner's applicable policy for approving or signing it.

Permanent registration and activation require separate explicit owner approval. After approval for registration, the owner may run the same script with `-Register -OwnerApproved`, the chosen `-Environment` and, for development, a fully qualified local `-ConfigPath`. Registration creates `GymDataPipelineV2` in the Task Scheduler root **disabled**. The script neither enables nor starts it and does not overwrite an existing task. Inspect its action, principal, trigger, disabled state and settings before any activation. Only after separate approval for activation may the owner enable the exact task. Live execution requires separate owner approval. Do not register a development task merely to preview it.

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

The original pipeline task's automatic 06:00 execution remains unobserved; automatic triggering, overlap and catch-up were verified with the isolated temporary task. No live Notion scheduling or development task activation was performed. A logged-in user and an available machine remain prerequisites, and the lock covers one machine and checkout. Mapped network drive validation remains a development configuration limitation. Power BI requires manual refresh; local notification attempts are described in the [orchestration guide](pipeline-orchestration.md).
