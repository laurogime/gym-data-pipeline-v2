"""Windows DPAPI and launcher checks using fictional secrets and temporary storage."""

import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'run_scheduled_pipeline.ps1'
pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows user-scoped DPAPI is required.')


def launch(tmp_path, scenario, child_code=0):
    """Use real temporary ACLs and DPAPI, but replace Python and notification execution."""
    root = tmp_path / 'fictional checkout with spaces'
    private = root / 'data' / 'private'
    private.mkdir(parents=True)
    python = root / '.venv' / 'Scripts' / 'python.exe'
    python.parent.mkdir(parents=True)
    python.write_text('fictional executable; never launched', encoding='ascii')
    config = root / 'fictional configuration.json'
    config.write_text('{}', encoding='ascii')
    program = r'''
$ErrorActionPreference = 'Stop'
. $env:GYM_TEST_LAUNCHER
function Get-CimInstance {
    [CmdletBinding()]
    param($ClassName, $Filter)
    if ($ClassName -ne 'Win32_LogicalDisk' -or $Filter -notmatch "^DeviceID = '([A-Za-z]:)'$") {
        throw 'Unexpected storage inspection.'
    }
    [pscustomobject]@{ DeviceID=$Matches[1]; DriveType=3 }
}
# Protect only this test's temporary directories, never the real private directory.
foreach ($directory in @($env:GYM_TEST_ROOT, (Join-Path $env:GYM_TEST_ROOT 'data'), (Join-Path $env:GYM_TEST_ROOT 'data\private'))) {
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl.SetOwner($user)
    foreach ($sid in @($user, [Security.Principal.SecurityIdentifier]::new('S-1-5-18'),
                       [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid,
            [Security.AccessControl.FileSystemRights]::FullControl,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',
            [Security.AccessControl.PropagationFlags]::None, [Security.AccessControl.AccessControlType]::Allow))
    }
    Set-Acl -LiteralPath $directory -AclObject $acl
}
$global:childCalls = 0
$global:alerts = 0
$global:prompts = 0
$global:tokenMatched = $false
$global:alertTokenAbsent = $true
function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    if (-not $AsSecureString) { throw 'Secure prompt required.' }
    $global:prompts++
    ConvertTo-SecureString -String 'fictional-notion-token' -AsPlainText -Force
}
function Invoke-LauncherPython {
    param($StartInfo)
    $global:childCalls++
    $global:tokenMatched = ($env:NOTION_TOKEN -ceq 'fictional-notion-token' -and
        $StartInfo.EnvironmentVariables['NOTION_TOKEN'] -ceq 'fictional-notion-token')
    $global:childInfo = $StartInfo
    if ($env:GYM_TEST_SCENARIO -eq 'startup_failure') { throw 'fictional-secret-error' }
    return [int]$env:GYM_TEST_CHILD_CODE
}
function Send-LauncherFailureNotification {
    param($PythonPath, $RepositoryRoot)
    $global:alerts++
    $global:alertTokenAbsent = [string]::IsNullOrEmpty($env:NOTION_TOKEN)
}
$private = Join-Path $env:GYM_TEST_ROOT 'data\private'
$credential = Join-Path $private 'scheduled-notion-token.dpapi'
$params = @{ RepositoryRoot=$env:GYM_TEST_ROOT; Configuration=$env:GYM_TEST_CONFIG }
$initial = $null
$refused = $null
if ($env:GYM_TEST_SCENARIO -in @('initialize', 'roundtrip', 'rotate', 'startup_failure', 'decrypt_failure', 'locked', 'unsafe_file_acl')) {
    $initial = Invoke-ScheduledPipeline -RepositoryRoot $env:GYM_TEST_ROOT -Initialize
}
if ($env:GYM_TEST_SCENARIO -eq 'initialize') {
    $code = $initial
} elseif ($env:GYM_TEST_SCENARIO -eq 'rotate') {
    $before = [IO.File]::ReadAllText($credential)
    $refused = Invoke-ScheduledPipeline -RepositoryRoot $env:GYM_TEST_ROOT -Initialize
    $unchanged = ([IO.File]::ReadAllText($credential) -ceq $before)
    $code = Invoke-ScheduledPipeline -RepositoryRoot $env:GYM_TEST_ROOT -Initialize -Rotate
} else {
    if ($env:GYM_TEST_SCENARIO -eq 'corrupt') {
        [IO.File]::WriteAllText($credential, 'fictional-invalid-ciphertext')
        Set-Acl -LiteralPath $credential -AclObject (New-LauncherFileAcl)
    }
    if ($env:GYM_TEST_SCENARIO -eq 'decrypt_failure') {
        function ConvertTo-SecureString { throw 'fictional-secret-error' }
    }
    if ($env:GYM_TEST_SCENARIO -eq 'directory_destination') {
        $null = New-Item -ItemType Directory -Path $credential
    }
    if ($env:GYM_TEST_SCENARIO -in @('unsafe_acl', 'unsafe_file_acl')) {
        # Modify returned ACL objects only: negative cases need no audit privileges
        # and never weaken even the temporary credential's actual protection.
        function Get-Acl {
            [CmdletBinding()]
            param($LiteralPath)
            $acl = Microsoft.PowerShell.Security\Get-Acl -LiteralPath $LiteralPath
            if ($env:GYM_TEST_SCENARIO -eq 'unsafe_acl' -and $LiteralPath -eq $private) {
                $acl.SetAccessRuleProtection($false, $true)
            }
            if ($env:GYM_TEST_SCENARIO -eq 'unsafe_file_acl' -and $LiteralPath -eq $credential) {
                $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                    [Security.Principal.SecurityIdentifier]::new('S-1-1-0'),
                    [Security.AccessControl.FileSystemRights]::Read, [Security.AccessControl.AccessControlType]::Allow))
            }
            return $acl
        }
    }
    $lock = $null
    if ($env:GYM_TEST_SCENARIO -eq 'locked') {
        $lock = [IO.File]::Open($credential, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
    }
    $env:NOTION_TOKEN = 'fictional-inherited-token'
    try { $code = Invoke-ScheduledPipeline @params } finally { if ($lock) { $lock.Dispose() } }
}
$ciphertextSafe = -not (Test-Path -LiteralPath $credential -PathType Leaf) -or
    -not ([IO.File]::ReadAllText($credential).Contains('fictional-notion-token'))
[pscustomobject]@{
    Code=$code; Initial=$initial; Refused=$refused; Unchanged=$unchanged
    ChildCalls=$global:childCalls; Alerts=$global:alerts; Prompts=$global:prompts
    TokenMatched=$global:tokenMatched; AlertTokenAbsent=$global:alertTokenAbsent
    TokenCleared=[string]::IsNullOrEmpty($env:NOTION_TOKEN); CiphertextSafe=$ciphertextSafe
    ChildEnvironmentCleared=($null -eq $global:childInfo -or -not $global:childInfo.EnvironmentVariables.ContainsKey('NOTION_TOKEN'))
    Arguments=$global:childInfo.Arguments; Executable=$global:childInfo.FileName
    WorkingDirectory=$global:childInfo.WorkingDirectory; UseShellExecute=$global:childInfo.UseShellExecute
} | ConvertTo-Json -Compress
'''
    env = dict(os.environ, GYM_TEST_LAUNCHER=str(SCRIPT), GYM_TEST_ROOT=str(root),
               GYM_TEST_CONFIG=str(config), GYM_TEST_SCENARIO=scenario,
               GYM_TEST_CHILD_CODE=str(child_code), NOTION_TOKEN='fictional-inherited-token')
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                             '-Command', program], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert all(secret not in result.stdout + result.stderr for secret in (
        'fictional-notion-token', 'fictional-inherited-token', 'fictional-secret-error'))
    return json.loads(result.stdout.strip().splitlines()[-1]), root, config


def test_explicit_initialization_never_launches_python(tmp_path):
    """Initialization uses the secure prompt and stores only DPAPI ciphertext."""
    result, _, _ = launch(tmp_path, 'initialize')
    assert result['Code'] == 0 and result['Prompts'] == 1
    assert result['ChildCalls'] == result['Alerts'] == 0
    assert result['CiphertextSafe'] is True and result['TokenCleared'] is True


@pytest.mark.parametrize('code', [0, 1, 2, 3, 17, 130])
def test_dpapi_roundtrip_and_original_exit_code(tmp_path, code):
    """The same Windows user decrypts a fictional token for the intended child only."""
    result, root, config = launch(tmp_path, 'roundtrip', code)
    assert result['Initial'] == 0 and result['Code'] == code and result['ChildCalls'] == 1
    assert result['TokenMatched'] is True and result['TokenCleared'] is True
    assert result['ChildEnvironmentCleared'] is True and result['Alerts'] == 0
    assert result['Arguments'] == ('-B -m scripts.run_pipeline --environment dev --config "' + str(config)
                                   + '" --allow-live-extraction --allow-live-processing')
    assert Path(result['Executable']) == root / '.venv' / 'Scripts' / 'python.exe'
    assert Path(result['WorkingDirectory']) == root and result['UseShellExecute'] is False


@pytest.mark.parametrize('scenario', ['missing', 'corrupt', 'unsafe_acl', 'decrypt_failure',
                                     'locked', 'unsafe_file_acl', 'directory_destination'])
def test_unusable_credentials_block_python_without_inherited_fallback(tmp_path, scenario):
    """Unsafe or unavailable credentials fail closed and attempt a sanitized alert."""
    result, _, _ = launch(tmp_path, scenario)
    assert result['Code'] == 2 and result['ChildCalls'] == 0
    assert result['Alerts'] == 1 and result['AlertTokenAbsent'] is True
    assert result['TokenCleared'] is True


def test_rotation_requires_explicit_authorization(tmp_path):
    """An existing credential survives refused initialization; explicit rotation is separate."""
    result, _, _ = launch(tmp_path, 'rotate')
    assert result['Initial'] == 0 and result['Refused'] == 2 and result['Unchanged'] is True
    assert result['Code'] == 0 and result['Prompts'] == 2
    assert result['ChildCalls'] == result['Alerts'] == 0 and result['CiphertextSafe'] is True


def test_python_startup_failure_clears_credentials_and_notifies(tmp_path):
    """A child startup exception cannot disclose or retain the decrypted token."""
    result, _, _ = launch(tmp_path, 'startup_failure')
    assert result['Code'] == 2 and result['ChildCalls'] == 1
    assert result['TokenCleared'] is True and result['ChildEnvironmentCleared'] is True
    assert result['Alerts'] == 1 and result['AlertTokenAbsent'] is True
