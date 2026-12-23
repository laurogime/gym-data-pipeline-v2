param(
    [string]$ReportPath,
    [switch]$Create
)

function Set-DashboardShortcut {
    <# Validate a local report and preview or create its desktop shortcut.
       Existing unrelated shortcuts are never deliberately overwritten. #>
    param(
        [string]$Target,
        [string]$Desktop,
        [object]$Shell,
        [bool]$CreateShortcut
    )
    if ([string]::IsNullOrWhiteSpace($Target) -or
        $Target -notmatch '^[A-Za-z]:\\[^:*?"<>|]*$') {
        throw 'Report target must be a fully qualified local path.'
    }
    try { $full = [IO.Path]::GetFullPath($Target) } catch { throw 'Invalid report target.' }
    if ([IO.Path]::GetExtension($full).ToLowerInvariant() -notin @('.pbip', '.pbix') -or
        -not (Test-Path -LiteralPath $full -PathType Leaf)) {
        throw 'Report target must be an existing PBIP or PBIX file.'
    }
    if ([string]::IsNullOrWhiteSpace($Desktop) -or -not (Test-Path -LiteralPath $Desktop -PathType Container)) {
        throw 'Current user Desktop is unavailable.'
    }
    $link = Join-Path $Desktop 'Workout Dashboard.lnk'
    if (Test-Path -LiteralPath $link) {
        $existing = $Shell.CreateShortcut($link)
        if ($existing.TargetPath -ine $full -or -not [string]::IsNullOrEmpty($existing.Arguments)) {
            throw 'Existing shortcut has a different target or arguments; it was not changed.'
        }
        Write-Output 'The intended shortcut already exists; no changes made.'
        return
    }
    if (-not $CreateShortcut) {
        Write-Output 'Preview passed. Use -Create to create the current user Desktop shortcut.'
        return
    }
    $shortcut = $Shell.CreateShortcut($link)
    $shortcut.TargetPath = $full
    $shortcut.Arguments = ''
    $shortcut.WorkingDirectory = [IO.Path]::GetDirectoryName($full)
    # Recheck immediately before Save to avoid knowingly overwriting another shortcut.
    if (Test-Path -LiteralPath $link) { throw 'Shortcut appeared during validation; no changes made.' }
    $shortcut.Save()
    Write-Output 'Dashboard shortcut created.'
}

# Dot-sourcing exposes the pure entry point to tests without touching the Desktop.
if ($MyInvocation.InvocationName -ne '.') {
    try {
        $desktop = [Environment]::GetFolderPath('DesktopDirectory')
        $shell = New-Object -ComObject WScript.Shell
        Set-DashboardShortcut -Target $ReportPath -Desktop $desktop -Shell $shell -CreateShortcut $Create.IsPresent
    } catch {
        Write-Error 'Dashboard shortcut could not be validated or created. Check the report target and existing shortcut.'
        exit 1
    }
}
