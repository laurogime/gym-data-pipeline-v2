[CmdletBinding()]
param(
    [string]$ConfigPath,
    [switch]$InitializeCredential,
    [switch]$RotateCredential
)

function Get-LauncherLocalPath {
    <# Return a validated absolute fixed-drive path or throw a safe error. #>
    param([string]$Path)
    if ([string]::IsNullOrWhiteSpace($Path) -or $Path -notmatch '^[A-Za-z]:[\\/]' -or
        $Path -match '[\x00-\x1f"<>|?*]' -or $Path.Substring(2).Contains(':') -or
        $Path -match '(?i)(^|[\\/])(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]|CONIN\$|CONOUT\$)(\.|[\\/]|$)' -or
        $Path -match '[ .]([\\/]|$)' -or $Path -match '(^|[\\/])\.{1,2}([\\/]|$)') {
        throw 'Unsupported launcher path.'
    }
    $drive = $Path.Substring(0, 2)
    $disks = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter ("DeviceID = '" + $drive + "'") -ErrorAction Stop)
    if ($disks.Count -ne 1 -or $disks[0].DeviceID -ine $drive -or $disks[0].DriveType -ne 3) {
        throw 'Unsupported launcher storage.'
    }
    return [IO.Path]::GetFullPath($Path)
}

function Assert-LauncherUnlinked {
    <# Reject redirects and multiply linked files along an existing path. #>
    param([string]$Path)
    $current = $Path
    while ($current) {
        $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or $item.LinkType) {
            throw 'Unsafe launcher storage.'
        }
        $current = [IO.Path]::GetDirectoryName($current)
    }
}

function Assert-LauncherAcl {
    <# Require trusted ownership and reject broad grants that could replace credentials.
       Private directories/files additionally need protected, current-user access. #>
    param([string]$Path, [bool]$Private)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $trusted = @($user, 'S-1-5-18', 'S-1-5-32-544')
    $acl = Get-Acl -LiteralPath $Path -ErrorAction Stop
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin $trusted -or
        ($Private -and -not $acl.AreAccessRulesProtected)) {
        throw 'Unsafe launcher permissions.'
    }
    $userControl = $false
    $writeRights = [Security.AccessControl.FileSystemRights]'Write, Delete, DeleteSubdirectoriesAndFiles, ChangePermissions, TakeOwnership'
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        $sid = $rule.IdentityReference.Value
        if ($sid -notin $trusted -and ($Private -or ($rule.FileSystemRights -band $writeRights) -ne 0)) {
            throw 'Unsafe launcher permissions.'
        }
        if ($sid -eq $user -and ($rule.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -eq 0 -and
            ($rule.FileSystemRights -band [Security.AccessControl.FileSystemRights]::FullControl) -eq [Security.AccessControl.FileSystemRights]::FullControl) {
            $userControl = $true
        }
    }
    if ($Private -and -not $userControl) { throw 'Unsafe launcher permissions.' }
}

function New-LauncherFileAcl {
    <# Build a protected file ACL before any encrypted credential bytes are written. #>
    $acl = [Security.AccessControl.FileSecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl.SetOwner($user)
    foreach ($sid in @($user, [Security.Principal.SecurityIdentifier]::new('S-1-5-18'),
                       [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))) {
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $sid, [Security.AccessControl.FileSystemRights]::FullControl, [Security.AccessControl.AccessControlType]::Allow))
    }
    return $acl
}

function Invoke-LauncherPython {
    <# Launch only the prepared executable directly and return its original exit code. #>
    param([Diagnostics.ProcessStartInfo]$StartInfo)
    $process = [Diagnostics.Process]::new()
    try {
        $process.StartInfo = $StartInfo
        if (-not $process.Start()) { throw 'Python startup failed.' }
        $process.WaitForExit()
        return $process.ExitCode
    } finally { $process.Dispose() }
}

function Send-LauncherFailureNotification {
    <# Attempt the existing fixed operational alert within a bounded, secret-free child. #>
    param([string]$PythonPath, [string]$RepositoryRoot)
    $process = $null
    try {
        if (-not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) { return }
        $info = [Diagnostics.ProcessStartInfo]::new()
        $info.FileName = $PythonPath
        $info.WorkingDirectory = $RepositoryRoot
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $info.EnvironmentVariables.Remove('NOTION_TOKEN')
        $info.Arguments = '-B -c "from scripts.local_notifications import notify; notify(''failure'', ''OPERATIONAL'', 0)"'
        $process = [Diagnostics.Process]::new()
        $process.StartInfo = $info
        if ($process.Start() -and -not $process.WaitForExit(12000)) {
            $process.Kill()
        }
    } catch {
        # Failure to alert must not hide or replace the launcher failure.
    } finally { if ($null -ne $process) { $process.Dispose() } }
}

function Invoke-ScheduledPipeline {
    <# Initialize user-scoped DPAPI ciphertext or execute authorized development arguments.
       Returns Python's exit code, or 2 for a sanitized launcher failure. Initialization
       never starts Python. The fixed private destination has no caller-supplied override. #>
    param([string]$RepositoryRoot, [string]$Configuration,
          [switch]$Initialize, [switch]$Rotate)
    $ErrorActionPreference = 'Stop'
    $secure = $null
    $pointer = [IntPtr]::Zero
    $plain = $null
    $info = $null
    $temporary = $null
    $createdTemporary = $false
    $python = $null
    # Never fall back to a token inherited from a shell or scheduled user profile.
    $env:NOTION_TOKEN = $null
    try {
        if ($Rotate -and -not $Initialize) { throw 'Rotation requires initialization.' }
        $root = Get-LauncherLocalPath $RepositoryRoot
        $private = Join-Path $root 'data\private'
        $credential = Join-Path $private 'scheduled-notion-token.dpapi'
        Assert-LauncherUnlinked $root
        Assert-LauncherAcl $root $false
        if (-not $Initialize) {
            $validatedPython = Get-LauncherLocalPath (Join-Path $root '.venv\Scripts\python.exe')
            Assert-LauncherUnlinked $validatedPython
            $python = $validatedPython
        }
        Assert-LauncherUnlinked $private
        Assert-LauncherAcl (Join-Path $root 'data') $false
        Assert-LauncherAcl $private $true
        $exists = Test-Path -LiteralPath $credential
        if ($exists) {
            if (-not (Test-Path -LiteralPath $credential -PathType Leaf)) { throw 'Unsafe credential destination.' }
            Assert-LauncherUnlinked $credential
            Assert-LauncherAcl $credential $true
        }
        if ($Initialize) {
            if (-not [string]::IsNullOrEmpty($Configuration) -or ($exists -and -not $Rotate)) {
                throw 'Credential initialization refused.'
            }
            $secure = Read-Host -Prompt 'Notion token (stored with Windows user-scoped DPAPI)' -AsSecureString
            if ($null -eq $secure -or $secure.Length -eq 0 -or $secure.Length -gt 4096) { throw 'Invalid credential.' }
            # Omitting a key uses Windows DPAPI under the current account, never plaintext.
            $encrypted = ConvertFrom-SecureString -SecureString $secure -ErrorAction Stop
            $temporary = Join-Path $private ('.scheduled-token-' + [Guid]::NewGuid().ToString() + '.tmp')
            $stream = [IO.FileStream]::new($temporary, [IO.FileMode]::CreateNew,
                [Security.AccessControl.FileSystemRights]::Write, [IO.FileShare]::None,
                4096, [IO.FileOptions]::None, (New-LauncherFileAcl))
            $createdTemporary = $true
            try {
                $bytes = [Text.Encoding]::ASCII.GetBytes($encrypted)
                $stream.Write($bytes, 0, $bytes.Length)
                $stream.Flush($true)
            } finally { $stream.Dispose() }
            if ($exists) {
                Assert-LauncherUnlinked $credential
                Assert-LauncherAcl $credential $true
                [IO.File]::Replace($temporary, $credential, [NullString]::Value)
            } else {
                # Move refuses a destination created concurrently; no silent overwrite.
                [IO.File]::Move($temporary, $credential)
            }
            $temporary = $null
            Assert-LauncherAcl $credential $true
            Write-Host 'Encrypted scheduled credential initialized for the current Windows account.'
            return 0
        }
        $config = Get-LauncherLocalPath $Configuration
        if (-not $exists -or -not (Test-Path -LiteralPath $python -PathType Leaf) -or
            -not (Test-Path -LiteralPath $config -PathType Leaf)) { throw 'Launcher prerequisite unavailable.' }
        # Hold the credential exclusively and bound the encrypted input before decryption.
        $stream = [IO.File]::Open($credential, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
        try {
            if ($stream.Length -eq 0 -or $stream.Length -gt 32768) { throw 'Invalid credential file.' }
            $reader = [IO.StreamReader]::new($stream, [Text.Encoding]::ASCII)
            try { $encrypted = $reader.ReadToEnd() } finally { $reader.Dispose() }
        } finally { $stream.Dispose() }
        $secure = ConvertTo-SecureString -String $encrypted -ErrorAction Stop
        $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
        if ([string]::IsNullOrWhiteSpace($plain) -or $plain.Length -gt 4096 -or $plain -match '[\x00-\x20\x7f]') {
            throw 'Invalid credential.'
        }
        $env:NOTION_TOKEN = $plain
        $info = [Diagnostics.ProcessStartInfo]::new()
        $info.FileName = $python
        $info.WorkingDirectory = $root
        $info.UseShellExecute = $false
        $info.EnvironmentVariables['NOTION_TOKEN'] = $plain
        $info.Arguments = '-B -m scripts.run_pipeline --environment dev --config "' + $config + '" --allow-live-extraction --allow-live-processing'
        return (Invoke-LauncherPython $info)
    } catch {
        $env:NOTION_TOKEN = $null
        Write-Host 'Scheduled launcher failed; inspect local storage, permissions and credential initialization before retrying.'
        if (-not $Initialize -and $python) { Send-LauncherFailureNotification $python $RepositoryRoot }
        return 2
    } finally {
        $env:NOTION_TOKEN = $null
        if ($null -ne $info) { $info.EnvironmentVariables.Remove('NOTION_TOKEN') }
        $plain = $null
        if ($pointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
        if ($null -ne $secure) { $secure.Dispose() }
        try {
            if ($createdTemporary -and $temporary -and [IO.File]::Exists($temporary)) { [IO.File]::Delete($temporary) }
        } catch {
            # An encrypted temporary file may need owner cleanup; never expose its path.
        }
    }
}

# Dot-sourcing enables isolated tests; ordinary invocation uses only this checkout.
if ($MyInvocation.InvocationName -ne '.') {
    $root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
    exit (Invoke-ScheduledPipeline -RepositoryRoot $root -Configuration $ConfigPath -Initialize:$InitializeCredential -Rotate:$RotateCredential)
}
