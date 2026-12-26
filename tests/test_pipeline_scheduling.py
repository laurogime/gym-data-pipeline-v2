"""PowerShell scheduler-definition checks with all Task Scheduler calls mocked."""

import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'scripts' / 'configure_pipeline_task.ps1'
pytestmark = pytest.mark.skipif(os.name != 'nt', reason='PowerShell Task Scheduler configuration targets Windows.')


def preview(tmp_path, environment, *, existing=False, other=False, register=False, approved=False,
            offset=8, dst=False, config_override=None, allow_mock_registration=False,
            drive_type=3, drive_error=False, classified_drive=None, synthetic_existing=False):
    """Evaluate preview with fake cmdlets and a fictional configuration containing spaces."""
    config = tmp_path / 'fictional config.json'
    config.write_text('{}', encoding='utf-8')
    program = r'''
function Get-CimInstance {
    [CmdletBinding()]
    param($ClassName, $Filter)
    if ($ClassName -ne 'Win32_LogicalDisk' -or $Filter -notmatch "^DeviceID = '([A-Za-z]:)'$") {
        throw 'Unexpected drive inspection.'
    }
    $drive = $Matches[1]
    $global:driveQueries += @($drive)
    $selected = [string]::IsNullOrEmpty($env:GYM_TEST_DRIVE) -or $drive -eq $env:GYM_TEST_DRIVE
    if ($selected -and $env:GYM_TEST_DRIVE_ERROR -eq '1') { throw 'fictional-private inspection detail' }
    if ($selected -and $env:GYM_TEST_DRIVE_TYPE -eq 'missing') { return }
    $type = if ($selected) { [int]$env:GYM_TEST_DRIVE_TYPE } else { 3 }
    [pscustomobject]@{ DeviceID = $drive; DriveType = $type }
}
function Get-TimeZone { [pscustomobject]@{ BaseUtcOffset = [TimeSpan]::FromHours([int]$env:GYM_TEST_OFFSET); SupportsDaylightSavingTime = ($env:GYM_TEST_DST -eq '1') } }
function Get-ScheduledTask {
    if ($env:GYM_TEST_OTHER -eq '1') {
        [pscustomobject]@{ TaskPath = '\'; TaskName = 'UnrelatedFictionalTask' }
    }
    if ($env:GYM_TEST_EXISTING -eq '1') {
        $name = if ($env:GYM_TEST_MODE -eq 'dev') { 'GymDataPipelineV2-Development' } else { 'GymDataPipelineV2' }
        [pscustomobject]@{ TaskPath = '\'; TaskName = $name;
            Principal = [pscustomobject]@{ UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value } }
    }
    if ($env:GYM_TEST_SYNTHETIC_EXISTING -eq '1') {
        [pscustomobject]@{ TaskPath = '\'; TaskName = 'GymDataPipelineV2'; State = 'Disabled';
            Principal = [pscustomobject]@{ UserId = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value } }
    }
}
function New-ScheduledTaskAction {
    param($Execute, $Argument, $WorkingDirectory)
    $global:capturedAction = [pscustomobject]@{ Execute = $Execute; Argument = $Argument; WorkingDirectory = $WorkingDirectory }
    return $global:capturedAction
}
function New-ScheduledTaskTrigger {
    param([switch]$Daily, $At)
    $global:capturedTrigger = [pscustomobject]@{ Daily = [bool]$Daily; At = $At }
    return $global:capturedTrigger
}
function New-ScheduledTaskPrincipal {
    param($UserId, $LogonType, $RunLevel)
    $global:capturedPrincipal = [pscustomobject]@{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel }
    return $global:capturedPrincipal
}
function New-ScheduledTaskSettingsSet {
    param([switch]$Disable, [switch]$StartWhenAvailable, $MultipleInstances, $ExecutionTimeLimit,
          [switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries)
    $global:capturedSettings = [pscustomobject]@{ InitiallyDisabled = [bool]$Disable; StartWhenAvailable = [bool]$StartWhenAvailable;
        MultipleInstances = $MultipleInstances; ExecutionTimeLimitSeconds = $ExecutionTimeLimit.TotalSeconds;
        AllowStartIfOnBatteries = [bool]$AllowStartIfOnBatteries; DontStopIfGoingOnBatteries = [bool]$DontStopIfGoingOnBatteries }
    return $global:capturedSettings
}
function Register-ScheduledTask {
    [CmdletBinding()]
    param($TaskName, $TaskPath, $Action, $Trigger, $Principal, $Settings, [switch]$Force)
    if ($env:GYM_TEST_MOCK_REGISTRATION -ne '1') { throw 'Registration must never be reached by these tests.' }
    $global:capturedRegistration = [pscustomobject]@{ TaskName = $TaskName; TaskPath = $TaskPath;
        Action = $Action; Trigger = $Trigger; Principal = $Principal; Settings = $Settings; Force = [bool]$Force }
}
$failed = $false
try {
    $params = @{ Environment = $env:GYM_TEST_MODE }
    if ($env:GYM_TEST_MODE -eq 'dev') { $params.ConfigPath = $env:GYM_TEST_CONFIG }
    if ($env:GYM_TEST_REGISTER -eq '1') { $params.Register = $true }
    if ($env:GYM_TEST_APPROVED -eq '1') { $params.OwnerApproved = $true }
    $result = & $env:GYM_TEST_SCRIPT @params
} catch { $failed = $true; $reason = $_.Exception.Message }
[pscustomobject]@{
    Failed = $failed
    Reason = $reason
    Preview = $result
    Action = $global:capturedAction
    Trigger = $global:capturedTrigger
    Principal = $global:capturedPrincipal
    PrincipalIsCurrent = ($global:capturedPrincipal.UserId -eq [System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
    Settings = $global:capturedSettings
    Registration = $global:capturedRegistration
    DriveQueries = @($global:driveQueries)
    PowerShellPath = (Join-Path $PSHOME 'powershell.exe')
} | ConvertTo-Json -Depth 5 -Compress
'''
    env = dict(os.environ, GYM_TEST_SCRIPT=str(SCRIPT), GYM_TEST_CONFIG=str(config) if config_override is None else config_override,
               GYM_TEST_MODE=environment, GYM_TEST_EXISTING='1' if existing else '0', GYM_TEST_OTHER='1' if other else '0',
               GYM_TEST_REGISTER='1' if register else '0', GYM_TEST_APPROVED='1' if approved else '0',
               GYM_TEST_OFFSET=str(offset), GYM_TEST_DST='1' if dst else '0',
               GYM_TEST_DRIVE_TYPE='missing' if drive_type is None else str(drive_type),
               GYM_TEST_DRIVE_ERROR='1' if drive_error else '0', GYM_TEST_DRIVE=classified_drive or '',
               GYM_TEST_SYNTHETIC_EXISTING='1' if synthetic_existing else '0',
               GYM_TEST_MOCK_REGISTRATION='1' if allow_mock_registration else '0')
    # The temporary process policy permits this local test script; no machine policy is changed.
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', program],
                            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), config


@pytest.mark.parametrize('environment', ['dev', 'synthetic-test'])
def test_preview_defines_daily_limited_task_without_registration(tmp_path, environment):
    """Validate the actual preview objects without calling Task Scheduler."""
    result, config = preview(tmp_path, environment)
    assert result['Failed'] is False and result['Preview']['Mode'] == 'Preview'
    assert result['Preview']['InitiallyEnabled'] is False and result['Registration'] is None
    assert result['Trigger'] == {'Daily': True, 'At': '06:00'}
    assert result['Settings'] == {'InitiallyDisabled': True, 'StartWhenAvailable': True, 'MultipleInstances': 'IgnoreNew',
                                  'ExecutionTimeLimitSeconds': 0, 'AllowStartIfOnBatteries': True,
                                  'DontStopIfGoingOnBatteries': True}
    assert result['Principal']['LogonType'] == 'Interactive' and result['Principal']['RunLevel'] == 'Limited'
    assert result['PrincipalIsCurrent'] is True
    action = result['Action']
    assert Path(action['WorkingDirectory']) == ROOT
    if environment == 'dev':
        assert result['Preview']['TaskName'] == 'GymDataPipelineV2-Development'
        assert Path(action['Execute']) == Path(result['PowerShellPath'])
        assert result['DriveQueries'] == [ROOT.drive, ROOT.drive, config.drive, Path(result['PowerShellPath']).drive]
        assert action['Argument'] == ('-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "' + str(ROOT / 'scripts' / 'run_scheduled_pipeline.ps1')
                                      + '" -ConfigPath "' + str(config) + '"')
        assert 'NOTION_TOKEN' not in action['Argument'] and '-ExecutionPolicy RemoteSigned' in action['Argument']
    else:
        assert result['Preview']['TaskName'] == 'GymDataPipelineV2'
        assert Path(action['Execute']) == ROOT / '.venv' / 'Scripts' / 'python.exe'
        assert action['Argument'].startswith('-B -m scripts.run_pipeline --environment synthetic-test')
        assert result['DriveQueries'] == [ROOT.drive, ROOT.drive]
        assert action['Argument'].endswith('--allow-test-write') and '--config' not in action['Argument']
        assert '--allow-live' not in action['Argument']


def test_registration_requires_approval_and_never_calls_real_scheduler(tmp_path):
    """A missing approval blocks the registration branch before the mocked command."""
    result, _ = preview(tmp_path, 'synthetic-test', register=True)
    assert result['Failed'] is True and 'separate owner approval' in result['Reason']


@pytest.mark.parametrize('environment', ['dev', 'synthetic-test'])
def test_existing_task_is_never_replaced(tmp_path, environment):
    """Even an existing task owned by the caller cannot be silently replaced."""
    result, _ = preview(tmp_path, environment, existing=True, register=True, approved=True,
                        allow_mock_registration=True)
    assert result['Failed'] is True and 'already exists' in result['Reason'] and result['Registration'] is None


def test_unrelated_task_is_not_modified_during_preview(tmp_path):
    """An unrelated existing task neither blocks preview nor triggers registration."""
    result, _ = preview(tmp_path, 'synthetic-test', other=True)
    assert result['Failed'] is False and result['Preview']['ExistingTask'] is False


@pytest.mark.parametrize('offset,dst', [(0, False), (8, True)])
def test_unapproved_time_zones_fail_before_task_definition(tmp_path, offset, dst):
    """A changing or non-Philippine offset cannot silently schedule the wrong hour."""
    result, _ = preview(tmp_path, 'synthetic-test', offset=offset, dst=dst)
    assert result['Failed'] is True and 'fixed UTC+08:00' in result['Reason']
    assert result['Action'] is None and result['Trigger'] is None


@pytest.mark.parametrize('path', [
    'C:drive-relative.json', r'\root-relative.json', '/root-relative.json',
    r'\\server\share\config.json', r'\\?\C:\device.json',
    r'\\.\C:\device.json', r'C:\invalid|name.json', r'C:\folder\..\config.json',
    r'C:\folder\config.json:stream', r'C:\NUL.txt', r'C:\folder\COM1.json',
    r'C:\folder\CONIN$', 'C:\\folder\\name.json ', '',
])
def test_development_rejects_nonlocal_or_malformed_configuration_paths(tmp_path, path):
    """Do not let partially qualified, network, device or ambiguous paths reach the task."""
    result, _ = preview(tmp_path, 'dev', config_override=path)
    assert result['Failed'] is True and result['Registration'] is None
    assert 'valid local configuration path' in result['Reason']


def test_development_accepts_fully_qualified_forward_slash_path_with_spaces(tmp_path):
    """Local absolute paths remain valid even with spaces and forward separators."""
    path = str(tmp_path / 'fictional config.json').replace('\\', '/')
    result, config = preview(tmp_path, 'dev', config_override=path)
    assert result['Failed'] is False
    assert '-ConfigPath "' + str(config) + '"' in result['Action']['Argument']


@pytest.mark.parametrize('drive_type', [0, 1, 2, 4, 5, 6, None])
@pytest.mark.parametrize('environment', ['dev', 'synthetic-test'])
def test_scheduler_rejects_unsupported_or_unclassified_execution_drive(tmp_path, drive_type, environment):
    """Only an established fixed drive may hold the scheduler's execution files."""
    result, _ = preview(tmp_path, environment, drive_type=drive_type)
    assert result['Failed'] is True and 'supported local fixed-drive storage' in result['Reason']
    assert result['Action'] is None and result['Registration'] is None


def test_development_rejects_mapped_configuration_drive(tmp_path):
    """A network-mapped drive letter cannot bypass the existing UNC rejection."""
    result, _ = preview(tmp_path, 'dev', config_override=r'Z:\fictional folder\config.json',
                        classified_drive='Z:', drive_type=4)
    assert result['Failed'] is True and 'supported local fixed-drive storage' in result['Reason']
    assert result['DriveQueries'] == [ROOT.drive, ROOT.drive, 'Z:']
    assert result['Action'] is None and result['Registration'] is None


@pytest.mark.parametrize('environment', ['dev', 'synthetic-test'])
def test_drive_inspection_failure_is_safe_and_blocks_registration(tmp_path, environment):
    """An unavailable storage query cannot fall back to an unverified task definition."""
    result, _ = preview(tmp_path, environment, drive_error=True, register=True, approved=True,
                        allow_mock_registration=True)
    assert result['Failed'] is True and 'supported local fixed-drive storage' in result['Reason']
    assert 'fictional-private' not in result['Reason']
    assert result['Action'] is None and result['Registration'] is None


@pytest.mark.parametrize('environment', ['dev', 'synthetic-test'])
def test_mocked_owner_approved_registration_creates_disabled_definition(tmp_path, environment):
    """The mocked registration receives disabled settings and the reviewed action."""
    result, config = preview(tmp_path, environment, register=True, approved=True, allow_mock_registration=True)
    assert result['Failed'] is False
    registration = result['Registration']
    expected_name = 'GymDataPipelineV2-Development' if environment == 'dev' else 'GymDataPipelineV2'
    assert registration['TaskName'] == expected_name and registration['TaskPath'] == '\\'
    assert registration['Force'] is False and registration['Settings']['InitiallyDisabled'] is True
    assert registration['Action'] == result['Action'] and registration['Trigger'] == {'Daily': True, 'At': '06:00'}
    assert registration['Principal']['LogonType'] == 'Interactive' and registration['Principal']['RunLevel'] == 'Limited'
    assert result['PrincipalIsCurrent'] is True
    assert str(ROOT) == registration['Action']['WorkingDirectory']
    if environment == 'dev':
        assert '-ConfigPath "' + str(config) + '"' in registration['Action']['Argument']
    else:
        assert registration['Action']['Argument'].endswith('--allow-test-write')


def test_development_registration_leaves_existing_synthetic_task_untouched(tmp_path):
    """The original disabled synthetic task is independent of development registration."""
    result, _ = preview(tmp_path, 'dev', synthetic_existing=True, other=True,
                        register=True, approved=True, allow_mock_registration=True)
    assert result['Failed'] is False
    assert result['Registration']['TaskName'] == 'GymDataPipelineV2-Development'
    assert result['Registration']['Settings']['InitiallyDisabled'] is True
    assert result['Registration']['Force'] is False
