[CmdletBinding()]
param(
    [ValidateSet('install', 'start', 'doctor', 'status', 'terminal')]
    [string]$Action = 'status',
    [ValidatePattern('^[A-Za-z0-9_-]{1,40}$')]
    [string]$Project
)

$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') {
    throw 'This launcher requires native Windows. Use scripts/install.sh on Linux.'
}
if ($Action -in @('status', 'terminal') -and -not $Project) {
    throw 'Specify -Project with the ID entered during setup.'
}

$Source = Split-Path -Parent $PSScriptRoot
$EnvironmentPath = Join-Path $env:LOCALAPPDATA 'CodexTelegramBridge\data\venv'
$Bridge = Join-Path $EnvironmentPath 'Scripts\codex-bridge.exe'
if ($Action -eq 'install') {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw 'Install uv first: winget install --id astral-sh.uv --exact'
    }
    if (-not (Test-Path -LiteralPath $EnvironmentPath)) {
        & uv venv --managed-python --python 3.13 $EnvironmentPath
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    $PreviousEnvironment = $env:UV_PROJECT_ENVIRONMENT
    try {
        $env:UV_PROJECT_ENVIRONMENT = $EnvironmentPath
        & uv sync --project $Source --frozen --no-dev --no-editable --reinstall-package codex-telegram-bridge
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
        $env:UV_PROJECT_ENVIRONMENT = $PreviousEnvironment
    }
    & $Bridge setup
    exit $LASTEXITCODE
}
if (-not (Test-Path -LiteralPath $Bridge)) {
    throw 'Run scripts/windows.ps1 -Action install first.'
}
switch ($Action) {
    'start' { & $Bridge windows-run }
    'doctor' { & $Bridge doctor }
    'status' { & $Bridge status $Project }
    'terminal' { & $Bridge attach --direct $Project }
}
exit $LASTEXITCODE
