[CmdletBinding()]
param(
    [ValidateSet('Collect','Ingest','DailyAll','SyncSidecar','VerifyOffline','Status','Healthcheck','ServeApi','BuildFrontend','Catchup','SyncHardData','SyncCsi800Observer','Brief')]
    [string]$Action = 'DailyAll',
    [ValidateSet('v7a','v5a')]
    [string]$Profile = 'v7a',
    [string]$Date,
    [string]$Python,
    [string]$ExportPhase3dV1,
    [switch]$AutoRefresh,
    [ValidateRange(1,65535)]
    [int]$Port = 8000,
    [switch]$LocalRuntime
)

$ErrorActionPreference = 'Stop'
$Repository = Split-Path -Parent $PSScriptRoot
if ($AutoRefresh -and ($Action -ne 'ServeApi' -or $Profile -ne 'v7a')) {
    throw '-AutoRefresh requires -Action ServeApi with the v7a profile'
}
$LocalActions = @('Catchup','SyncHardData','SyncCsi800Observer','Brief')
if ($Profile -ne 'v7a' -and ($LocalRuntime -or $Action -in $LocalActions)) {
    throw 'Local workbench actions and -LocalRuntime require the v7a profile'
}
if ($Action -eq 'BuildFrontend') {
    $Node = Join-Path $Repository 'data/fetch_cache/runtimes/node_modules/node/bin/node.exe'
    $NpmCli = Join-Path $Repository 'frontend/.npm-tools/cli/package/bin/npm-cli.js'
    Push-Location -LiteralPath (Join-Path $Repository 'frontend')
    try {
        if ((Test-Path -LiteralPath $Node -PathType Leaf) -and (Test-Path -LiteralPath $NpmCli -PathType Leaf)) {
            $env:Path = (Split-Path -Parent $Node) + ';' + $env:Path
            $Npm = $Node
            $NpmArgs = @($NpmCli)
        } else {
            $Npm = (Get-Command npm.cmd -ErrorAction Stop).Source
            $NpmArgs = @()
        }
        & $Npm @NpmArgs run typecheck
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        & $Npm @NpmArgs run build
        exit $LASTEXITCODE
    } finally {
        Pop-Location
    }
}
if (-not $Python) {
    $Python = Join-Path $Repository 'data/fetch_cache/runtimes/batch1-py311/Scripts/python.exe'
} else {
    $Python = (Get-Command $Python -ErrorAction Stop).Source
}
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python 3.11 was not found at $Python"
}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$Collector = Join-Path $PSScriptRoot 'collect_forward_session.py'
$CollectArgs = @()
if ($Date) { $CollectArgs += @('--date', $Date) }
if ($ExportPhase3dV1) { $CollectArgs += @('--export-phase3d-v1', $ExportPhase3dV1) }

Push-Location -LiteralPath $Repository
try {
    & $Python -B -X utf8 -c 'from core.integrity import require_runtime_guard; require_runtime_guard()'
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if ($Profile -eq 'v7a') {
        if ($Action -eq 'ServeApi' -and $AutoRefresh) {
            & $Python -B -X utf8 -m scripts.local_workbench up --port $Port
            exit $LASTEXITCODE
        }
        if ($Action -in 'Catchup','Brief') {
            $Command = if ($Action -eq 'Catchup') { 'sync' } else { 'brief' }
            & $Python -B -X utf8 -m scripts.local_workbench $Command
            exit $LASTEXITCODE
        }
        if ($LocalRuntime -or $Action -in $LocalActions) {
            $Runtime = & $Python -B -X utf8 -c 'from scripts.local_workbench import initialize_runtime; print(initialize_runtime())'
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            $env:PHASE7A_DIR = $Runtime
            $env:PHASE7A_DB = Join-Path $Runtime 'shadow_v7a.sqlite3'
            $env:PHASE7A_OPS_LOCK = Join-Path $Runtime 'ops/execution.lock'
            $env:PHASE7A_MANIFEST = Join-Path $Runtime 'phase7a_manifest.json'
            $env:PHASE7A_SQLITE_WAL = '0'
        }
        if ($Action -eq 'ServeApi') {
            $Dist = if ($env:PHASE7A_FRONTEND_DIST) { $env:PHASE7A_FRONTEND_DIST } else { 'frontend/dist' }
            $Index = Join-Path $Dist 'index.html'
            Write-Host "Frontend index detected: $(Test-Path -LiteralPath $Index -PathType Leaf) ($Index)"
            Write-Host "Local URL: http://127.0.0.1:$Port/"
            & $Python -B -X utf8 -m uvicorn backend.app.main:app --host 127.0.0.1 --port $Port
        } elseif ($Action -in 'Status','Healthcheck') {
            $Runner = Join-Path $PSScriptRoot 'run_phase7a_shadow.py'
            & $Python -B -X utf8 $Runner ('--' + $Action.ToLowerInvariant())
        } elseif ($Action -eq 'SyncSidecar') {
            $SidecarArgs = @()
            if ($Date) { $SidecarArgs += @('--date', $Date) }
            & $Python -B -X utf8 (Join-Path $PSScriptRoot 'collect_xasset_sidecar.py') @SidecarArgs
        } elseif ($Action -in 'SyncHardData','SyncCsi800Observer') {
            if (-not $Date) {
                $Date = & $Python -B -X utf8 -c 'import os; from pathlib import Path; from scripts.poll_local_shadow import latest; print(latest(Path(os.environ["PHASE7A_DB"]))[0])'
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            }
            $Module = if ($Action -eq 'SyncHardData') { 'scripts.sync_phase19_hard_data' } else { 'scripts.sync_phase19_csi800_observer' }
            & $Python -B -X utf8 -m $Module --date $Date
        } elseif ($Action -in 'DailyAll','Collect') {
            $NotifyDay = $Date
            if (-not $NotifyDay) {
                $NotifyDay = & $Python -B -X utf8 -c 'from datetime import datetime; from zoneinfo import ZoneInfo; print(datetime.now(ZoneInfo("Asia/Shanghai")).date())'
                if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
                $CollectArgs += @('--date', $NotifyDay)
            }
            & $Python -B -X utf8 -m backend.app.services.ops_service --action $Action @CollectArgs
            $CollectionExit = $LASTEXITCODE
            if ($env:SHADOW_NOTIFY_WEBHOOK_URL -or $env:SHADOW_SMTP_HOST -or $env:SHADOW_WECOM_CORP_ID -or
                $env:SHADOW_SERVERCHAN_SENDKEY -or $env:SHADOW_PUSHPLUS_TOKEN) {
                $StatusDir = if ($env:PHASE7A_DIR) { $env:PHASE7A_DIR } else { 'reports/phase7a_service_shadow' }
                $NotifyArgs = @('--status-dir', $StatusDir, '--exit-code', $CollectionExit,
                    '--action', $Action, '--date', $NotifyDay)
                if ($env:SHADOW_NOTIFY_DRY_RUN -eq '1') { $NotifyArgs += '--dry-run' }
                & $Python -B -X utf8 (Join-Path $PSScriptRoot 'notify_shadow_event.py') @NotifyArgs
                if ($LASTEXITCODE -ne 0) { [Console]::Error.WriteLine("Shadow notification failed (exit=$LASTEXITCODE)") }
            }
            exit $CollectionExit
        } else {
            & $Python -B -X utf8 -m backend.app.services.ops_service --action $Action @CollectArgs
        }
        exit $LASTEXITCODE
    }
    if ($Action -in 'ServeApi','SyncSidecar') {
        throw "$Action requires the v7a profile"
    }
    $Runner = Join-Path $PSScriptRoot 'run_phase5a_multi_shadow.py'
    if ($Action -in 'Collect','DailyAll') {
        & $Python -B -X utf8 $Collector --profile v5a-continuation @CollectArgs
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    switch ($Action) {
        'Ingest'        { & $Python -B -X utf8 $Runner --continuation --ingest-ready }
        'DailyAll'      { & $Python -B -X utf8 $Runner --continuation --ingest-ready }
        'VerifyOffline' { & $Python -B -X utf8 $Runner --continuation --verify-offline }
        'Status'        { & $Python -B -X utf8 $Runner --continuation --status }
        'Healthcheck'   { & $Python -B -X utf8 $Runner --continuation --healthcheck }
    }
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
