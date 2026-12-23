"""Test shortcut validation with a fake shell and temporary Desktop only."""

import json
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'create_dashboard_shortcut.ps1'


def invoke(target, desktop, create=False, existing=None):
    """Call the dot-sourced function with a fake COM shell and return safe results."""
    program = r'''
$data = [Console]::In.ReadToEnd() | ConvertFrom-Json
$scriptPath = $data.script
. $scriptPath
$global:saves = 0
$global:existingTarget = $data.existing
$shell = New-Object psobject
$shell | Add-Member ScriptMethod CreateShortcut {
    param($path)
    $item = New-Object psobject -Property @{TargetPath=$global:existingTarget; Arguments=$data.arguments; WorkingDirectory=''}
    $item | Add-Member ScriptMethod Save { $global:saves++; $global:saved = $this }
    return $item
}
try {
    $null = Set-DashboardShortcut -Target $data.target -Desktop $data.desktop -Shell $shell -CreateShortcut $data.create
    @{ok=$true; saves=$global:saves; target=$global:saved.TargetPath; arguments=$global:saved.Arguments} | ConvertTo-Json -Compress
} catch { @{ok=$false; saves=$global:saves; error=$_.Exception.Message} | ConvertTo-Json -Compress }
'''
    inputs = json.dumps({'script': str(SCRIPT), 'target': str(target), 'desktop': str(desktop),
                         'create': create, 'existing': existing or '', 'arguments': ''})
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', program],
                            input=inputs, capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout)


def test_preview_and_creation_use_only_report_target(tmp_path):
    """Paths with spaces work, while preview does not invoke Save."""
    desktop = tmp_path / 'fictional Desktop'
    desktop.mkdir()
    target = tmp_path / 'fictional report.pbip'
    target.write_text('{}', encoding='utf-8')
    preview = invoke(target, desktop)
    assert preview['ok'] is True and preview['saves'] == 0, preview
    result = invoke(target, desktop, create=True)
    assert result == {'ok': True, 'saves': 1, 'target': str(target), 'arguments': ''}
    assert not (desktop / 'Workout Dashboard.lnk').exists()


@pytest.mark.parametrize('name', ['missing.pbip', 'program.exe', 'bad?.pbix', 'relative.pbip', r'\\server\share\report.pbip', r'C:report.pbip'])
def test_invalid_targets_are_rejected(tmp_path, name):
    """Missing, unsupported and malformed targets cannot create a shortcut."""
    target = name if name in ('relative.pbip', r'\\server\share\report.pbip', r'C:report.pbip') else tmp_path / name
    if name == 'program.exe':
        target.write_text('fictional', encoding='utf-8')
    result = invoke(target, tmp_path, create=True)
    assert result['ok'] is False and result['saves'] == 0


def test_existing_shortcut_is_not_overwritten(tmp_path):
    """An unrelated target is preserved; an identical target is idempotent."""
    target = tmp_path / 'report.pbix'
    target.write_text('fictional', encoding='utf-8')
    link = tmp_path / 'Workout Dashboard.lnk'
    link.write_text('untouched', encoding='utf-8')
    assert invoke(target, tmp_path, create=True, existing=str(tmp_path / 'other.pbix'))['ok'] is False
    assert link.read_text(encoding='utf-8') == 'untouched'
    assert invoke(target, tmp_path, create=True, existing=str(target))['saves'] == 0
