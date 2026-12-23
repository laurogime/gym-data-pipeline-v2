[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('dev', 'synthetic-test')]
    [string]$Environment,

    [string]$ConfigPath,
    [switch]$Register,
    [switch]$OwnerApproved
)

$ErrorActionPreference = 'Stop'
$taskName = 'GymDataPipelineV2'
$taskPath = '\'
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$pythonPath = Join-Path $repoRoot '.venv\Scripts\python.exe'
$timezone = Get-TimeZone

# A local 06:00 trigger is Philippine time only while this fixed-offset check holds.
if ($timezone.BaseUtcOffset -ne [TimeSpan]::FromHours(8) -or $timezone.SupportsDaylightSavingTime) {
    throw 'The local Windows time zone must be a fixed UTC+08:00 zone.'
}
if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
    throw 'The project Python executable is unavailable.'
}
if ($OwnerApproved -and -not $Register) {
    throw 'Owner approval applies only to explicit registration.'
}

if ($Environment -eq 'dev') {
    if ([string]::IsNullOrWhiteSpace($ConfigPath) -or
        $ConfigPath -notmatch '^[A-Za-z]:[\\/]' -or
        $ConfigPath -match '[\x00-\x1f"<>|?*]' -or
        $ConfigPath.Substring(2).Contains(':') -or
        $ConfigPath -match '(?i)(^|[\\/])(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]|CONIN\$|CONOUT\$)(\.|[\\/]|$)' -or
        $ConfigPath -match '[ .]([\\/]|$)' -or
        $ConfigPath -match '(^|[\\/])\.{1,2}([\\/]|$)') {
        throw 'A valid local configuration path is required.'
    }
    try {
        $absoluteConfig = [System.IO.Path]::GetFullPath($ConfigPath)
        $configExists = Test-Path -LiteralPath $absoluteConfig -PathType Leaf -ErrorAction Stop
    } catch {
        throw 'The development configuration file is unavailable.'
    }
    if (-not $configExists) {
        throw 'The development configuration file is unavailable.'
    }
    # Windows paths cannot contain a double quote; quote the complete argument.
    $arguments = '-B -m scripts.run_pipeline --environment dev --config "' + $absoluteConfig + '" --allow-live-extraction --allow-live-processing'
} else {
    if (-not [string]::IsNullOrEmpty($ConfigPath)) {
        throw 'Synthetic execution does not accept a configuration path.'
    }
    $arguments = '-B -m scripts.run_pipeline --environment synthetic-test --allow-test-write'
}

$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$account = $identity.Name
$accountSid = $identity.User.Value
# Inspect but never alter an existing task, including one owned by another account.
$existing = @(Get-ScheduledTask -ErrorAction Stop | Where-Object {
    $_.TaskPath -eq $taskPath -and $_.TaskName -eq $taskName
})
if ($existing.Count -gt 1) {
    throw 'The task identity is ambiguous.'
}
if ($existing.Count -eq 1) {
    try {
        $owner = $existing[0].Principal.UserId
        $ownerSid = if ($owner -match '^S-1-') {
            ([System.Security.Principal.SecurityIdentifier]$owner).Value
        } else {
            ([System.Security.Principal.NTAccount]$owner).Translate(
                [System.Security.Principal.SecurityIdentifier]).Value
        }
    } catch {
        throw 'The existing task owner cannot be verified.'
    }
    if ($ownerSid -ne $accountSid) {
        throw 'The existing task belongs to another account.'
    }
}

$action = New-ScheduledTaskAction -Execute $pythonPath -Argument $arguments -WorkingDirectory $repoRoot
$trigger = New-ScheduledTaskTrigger -Daily -At '06:00'
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -Disable -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

if (-not $Register) {
    # Preview creates definitions only; it does not register, enable, or start a task.
    [pscustomobject]@{
        Mode = 'Preview'
        Environment = $Environment
        LocalTime = '06:00'
        TimeZone = 'fixed UTC+08:00'
        ExistingTask = ($existing.Count -eq 1)
        InitiallyEnabled = $false
        Logon = 'Interactive'
        RunLevel = 'Limited'
        StartWhenAvailable = $true
        MultipleInstances = 'IgnoreNew'
    }
    return
}
if (-not $OwnerApproved) {
    throw 'Registration requires separate owner approval.'
}
if ($existing.Count -ne 0) {
    throw 'The task already exists and will not be replaced.'
}
Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $action -Trigger $trigger -Principal $principal -Settings $settings -ErrorAction Stop | Out-Null
Write-Output 'Task registered disabled; inspect it before separately approved activation.'
