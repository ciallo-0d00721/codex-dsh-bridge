param(
    [ValidateSet('doctor', 'check-network', 'verify-live', 'run', 'panel')][string]$Command = 'doctor',
    [string]$Workspace,
    [string]$TaskFile,
    [string]$ContinueFrom,
    [ValidateRange(1, 65535)][int]$Port = 18763,
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$bridge = Join-Path $PSScriptRoot 'bridge.py'
$arguments = @($bridge, $Command)
if ($Command -eq 'panel') {
    $arguments += @('--port', $Port)
    if ($NoBrowser) { $arguments += '--no-browser' }
}
if ($Command -eq 'run') {
    if (-not $Workspace -or -not $TaskFile) { throw 'Run requires -Workspace and -TaskFile.' }
    $arguments += @('--workspace', $Workspace, '--task-file', $TaskFile)
    if ($ContinueFrom) { $arguments += @('--continue-from', $ContinueFrom) }
}
& $python @arguments
exit $LASTEXITCODE
