"""Best-effort local Windows notifications using fixed, non-sensitive text."""

import json
import math
import subprocess
import sys


STAGES = {'SCHEMA', 'EXTRACTION', 'BRONZE', 'SILVER', 'GOLD', 'OPERATIONAL'}
MESSAGES = {
    'failure': 'Pipeline or operational failure. Inspect the local summary and logs before retrying.',
    'unknown': 'Execution outcome may be unknown. Inspect the local summary and logs before retrying.',
    'incomplete': 'A previous execution may be incomplete or active. Inspect local logs before retrying.',
}

# Input is JSON on stdin, never interpolated into the PowerShell program.
_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$message = [Console]::In.ReadToEnd() | ConvertFrom-Json
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = New-Object System.Windows.Forms.NotifyIcon
try {
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.Visible = $true
    $icon.ShowBalloonTip(4000, 'Gym pipeline', $message.text, [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Seconds 4
} finally { $icon.Dispose() }
'''


def notify(kind, stage, elapsed):
    """Attempt an allowlisted notification; return false on unsupported or failed delivery.

    Inputs are a fixed category, a known stage and elapsed seconds. A successful
    subprocess only indicates an attempt, not that Windows displayed the message.
    """
    if sys.platform != 'win32' or kind not in MESSAGES or stage not in STAGES:
        return False
    if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed):
        return False
    seconds = max(0, min(int(elapsed), 999999))
    text = f'{MESSAGES[kind]} Stage: {stage}. Execution time: {seconds} seconds.'
    try:
        result = subprocess.run(
            ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', _SCRIPT],
            input=json.dumps({'text': text}), text=True, capture_output=True,
            timeout=8, check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
