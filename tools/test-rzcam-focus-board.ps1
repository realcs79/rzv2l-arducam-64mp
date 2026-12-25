# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# One-line board test: autofocus once + 8 tiles held at that position + one forced SSH drop + resume.
# Runs run-rzcam-tiles-auto.ps1 -Autofocus and kills only its own ssh process when tile_02 is reported.
# Needs a clean boot with the AF overlay active. Never reboots the board or touches /boot.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File ".\tools\test-rzcam-focus-board.ps1" -Board $env:RZBOARD_IP
[CmdletBinding()]
param(
    [string]$Board = [string]$env:RZBOARD_IP,

    [string]$OutBase = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# Not a param default: $PSScriptRoot is empty there in PowerShell 5.1. Same folder as the runner's default.
if (-not $OutBase) { $OutBase = Join-Path (Split-Path -Parent $PSScriptRoot) 'retrieved\rzcam-tiles' }

$script:Dropped = $false
$Log = New-Object System.Collections.Generic.List[string]
$RunError = ''
try {
    & (Join-Path $PSScriptRoot 'run-rzcam-tiles-auto.ps1') -Board $Board -OutBase $OutBase -Autofocus 6>&1 | ForEach-Object {
        $line = [string]$_
        Write-Host $line
        $Log.Add($line)
        if (-not $script:Dropped -and $line -match '^TILES_ACQUIRED=tile_02') {
            foreach ($p in @(Get-CimInstance Win32_Process -Filter "ParentProcessId=$PID" | Where-Object { $_.CommandLine -match 'job\.sh' })) {
                Write-Host "[TEST] tile_02 촬영 직후 SSH 연결을 일부러 끊습니다 (pid $($p.ProcessId))."
                & taskkill.exe /T /F /PID $p.ProcessId | Out-Null
                $script:Dropped = $true
            }
        }
    }
}
catch {
    # A stitch failure also lands here; the checks below decide focus/resume separately.
    $RunError = $_.Exception.Message
}

$Fails = New-Object System.Collections.Generic.List[string]
function Assert-Check {
    param([bool]$Ok, [string]$Name)
    Write-Host "  $(if ($Ok) { 'OK  ' } else { 'FAIL' }) $Name"
    if (-not $Ok) { $Fails.Add($Name) }
}

Write-Host ''
Write-Host '=== focus + reconnect check ==='
Assert-Check ($script:Dropped -and @($Log | Where-Object { $_ -like '*SSH 연결이 끊겼습니다*' }).Count -ge 1) 'ssh_dropped_and_reconnected'
Assert-Check ($Log.Contains('CAPTURE_STATUS=COMPLETE')) 'capture_complete'
$Dirs = @($Log | Where-Object { $_ -like 'RZCAM_TILES_DIR=*' } | Select-Object -Unique)
Assert-Check ($Dirs.Count -eq 1) 'captured_only_once'
$Pos = 'none'
if ($Dirs.Count -eq 1) {
    $Dir = Join-Path $OutBase (($Dirs[0] -split '/')[-1])
    try {
        $Mf = Get-Content -LiteralPath (Join-Path $Dir 'manifest.json') -Raw | ConvertFrom-Json
        $Af = Get-Content -LiteralPath (Join-Path $Dir 'autofocus.json') -Raw | ConvertFrom-Json
        $Pos = $Mf.lens_position
        Assert-Check ($Mf.focus_source -eq 'autofocus' -and $null -ne $Pos -and $Pos -eq $Af.best_position) "manifest_position_equals_autofocus_result ($Pos)"
        $TilePos = @($Mf.tiles | ForEach-Object { (Get-Content -LiteralPath (Join-Path $Dir $_) -Raw | ConvertFrom-Json).lens_position })
        Assert-Check ($TilePos.Count -eq 8 -and @($TilePos | Where-Object { $_ -ne $Pos }).Count -eq 0) 'all_8_tiles_same_position'
    }
    catch {
        Assert-Check $false "result_files_readable: $($_.Exception.Message)"
    }
}
$Stitch = @($Log | Where-Object { $_ -like 'STITCH_STATUS=*' }) | Select-Object -Last 1
Write-Host "IMAGE_$(if ($Stitch) { $Stitch } else { 'STITCH_STATUS=NOT_RUN' })"
if ($RunError) { Write-Host "RUNNER_ERROR=$RunError" }
if ($Fails.Count -gt 0) {
    Write-Host "FOCUS_RECONNECT_TEST=FAIL lens_position=$Pos failed=$($Fails -join ',')"
    exit 1
}
Write-Host "FOCUS_RECONNECT_TEST=PASS lens_position=$Pos"
