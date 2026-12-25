# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# PC-only one-line offline re-verification and re-stitching runner for an already-retrieved
# 4x2 capture directory. NEVER connects to the board (no ssh/scp) and NEVER modifies any
# original retrieved file; all new reports and stitched images are written into a brand-new
# subfolder (default: <CaptureDir>\reverify-<timestamp>) or caller-specified -OutDir.
#
# PowerShell 5.1 and 7+ compatible.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File "...\tools\reverify-tiles-4x2.ps1"
#   powershell -NoProfile -ExecutionPolicy Bypass -File "...\tools\reverify-tiles-4x2.ps1" -CaptureDir "...\retrieved\tiles-4x2\fullres-tiles.hDTBV7"

[CmdletBinding()]
param(
    [string]$CaptureDir = '',

    [string]$CalibReport = '',

    [string]$OutSubdir = '',

    [string]$OutDir = '',

    [double]$FailZncc = 0.85,

    [double]$FailT = 4.0
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-NativeSafe {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [switch]$StreamOutput
    )
    $lines = New-Object System.Collections.Generic.List[string]
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Arguments 2>&1 | ForEach-Object {
            $text = if ($_ -is [System.Management.Automation.ErrorRecord]) {
                $_.Exception.Message
            } else {
                [string]$_
            }
            if ($StreamOutput) {
                Write-Host $text
            }
            $lines.Add($text)
        }
        $rc = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $prevEap
    }
    return [pscustomobject]@{
        ExitCode = $rc
        Lines    = $lines
    }
}

function Get-Sha256Hex {
    param([Parameter(Mandatory = $true)][string]$LiteralPath)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $fs = [System.IO.File]::OpenRead($LiteralPath)
    try {
        $bytes = $sha.ComputeHash($fs)
        return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    }
    finally {
        $fs.Dispose()
        $sha.Dispose()
    }
}

function Verify-LocalSha256Sums {
    param(
        [Parameter(Mandatory = $true)][string]$DirPath
    )
    $sumsPath = Join-Path $DirPath 'SHA256SUMS'
    if (-not (Test-Path -LiteralPath $sumsPath)) {
        throw "STOP [1/4 integrity]: SHA256SUMS missing at $sumsPath"
    }
    $fails = 0
    $total = 0
    foreach ($line in (Get-Content -LiteralPath $sumsPath)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split '  ', 2
        if ($parts.Count -ne 2) {
            Write-Host "  MALFORMED: $line"
            $fails++
            continue
        }
        $expHash = $parts[0].Trim().ToLowerInvariant()
        $relPath = ($parts[1].Trim() -replace '^\./', '') -replace '/', '\'
        $fullPath = Join-Path $DirPath $relPath
        $total++
        if (-not (Test-Path -LiteralPath $fullPath)) {
            Write-Host "  MISSING : $relPath"
            $fails++
            continue
        }
        $actHash = Get-Sha256Hex -LiteralPath $fullPath
        if ($actHash -ne $expHash) {
            Write-Host "  MISMATCH: $relPath"
            $fails++
        }
    }
    if ($fails -gt 0 -or $total -eq 0) {
        throw "STOP [1/4 integrity]: SHA256SUMS check failed ($fails failed of $total) in $DirPath"
    }
    Write-Host "  Original capture SHA256SUMS verified: $total/$total OK (originals read-only)"
}

$DraftRoot = Split-Path -Parent $PSScriptRoot
$VerifyScript = Join-Path $DraftRoot 'fullres\trial-tiles\verify_tiles.py'
$StitchScript = Join-Path $DraftRoot 'fullres\trial-tiles\stitch_4x2.py'

if ([string]::IsNullOrWhiteSpace($CaptureDir)) {
    $tiles4x2Root = Join-Path $DraftRoot 'retrieved\tiles-4x2'
    if (Test-Path -LiteralPath $tiles4x2Root) {
        $latestCap = @(Get-ChildItem -Path $tiles4x2Root -Directory | Where-Object {
            Test-Path -LiteralPath (Join-Path $_.FullName 'manifest.json')
        } | Sort-Object LastWriteTime -Descending) | Select-Object -First 1
        if ($null -ne $latestCap) {
            $CaptureDir = $latestCap.FullName
        }
    }
}
if ([string]::IsNullOrWhiteSpace($CaptureDir) -or -not (Test-Path -LiteralPath $CaptureDir)) {
    throw "STOP [preflight]: 4x2 capture directory not found (pass -CaptureDir <path>)"
}
$CaptureDirFull = (Resolve-Path -LiteralPath $CaptureDir).Path

if ([string]::IsNullOrWhiteSpace($CalibReport)) {
    $calibRoot = Join-Path $DraftRoot 'retrieved\tiles-calib3'
    if (Test-Path -LiteralPath $calibRoot) {
        $latestCalib = @(Get-ChildItem -Path $calibRoot -Directory | ForEach-Object {
            $cand = Join-Path $_.FullName 'registration-report.json'
            if (Test-Path -LiteralPath $cand) { Get-Item -LiteralPath $cand }
        } | Sort-Object LastWriteTime -Descending) | Select-Object -First 1
        if ($null -ne $latestCalib) {
            $CalibReport = $latestCalib.FullName
        }
    }
}

foreach ($reqPath in @(
    @{ Name = 'verify_tiles.py'; Path = $VerifyScript },
    @{ Name = 'stitch_4x2.py'; Path = $StitchScript },
    @{ Name = 'manifest.json'; Path = (Join-Path $CaptureDirFull 'manifest.json') }
)) {
    if (-not (Test-Path -LiteralPath $reqPath.Path)) {
        throw "STOP [preflight]: required file missing ($($reqPath.Name)): $($reqPath.Path)"
    }
}
if ([string]::IsNullOrWhiteSpace($CalibReport) -or -not (Test-Path -LiteralPath $CalibReport)) {
    throw "STOP [preflight]: passed calib-3 registration-report.json not found (pass -CalibReport <path>)"
}
if (-not (Get-Command 'python' -ErrorAction SilentlyContinue)) {
    throw "STOP [preflight]: python not found in PATH"
}

Write-Host "[1/4] Verifying untouched original capture SHA256SUMS and calib-3 gate (PC-only, no board access)..."
Verify-LocalSha256Sums -DirPath $CaptureDirFull

$calibObj = Get-Content -LiteralPath $CalibReport -Raw | ConvertFrom-Json
if ([string]$calibObj.overall_verdict -ne 'PASS_ALL_SEAMS_EXACT_1TO1') {
    throw "STOP [1/4 calib-3 gate]: calib report did not pass ($($calibObj.overall_verdict)) at $CalibReport"
}
Write-Host "  CALIB3_REPORT=PASS build_id=$($calibObj.module_build_id) path=$CalibReport"

Write-Host "[2/4] Preparing new output folder (original capture files will NOT be modified)..."
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    if ([string]::IsNullOrWhiteSpace($OutSubdir)) {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $suffix = [guid]::NewGuid().ToString('N').Substring(0, 6)
        $OutSubdir = "reverify-$stamp-$suffix"
    }
    if ($OutSubdir -match '[\\/:*?"<>|]' -or $OutSubdir -eq '.' -or $OutSubdir -eq '..') {
        throw "STOP [2/4 output]: invalid -OutSubdir name: $OutSubdir"
    }
    $TargetOutDir = Join-Path $CaptureDirFull $OutSubdir
} else {
    $TargetOutDir = $OutDir
}

if (Test-Path -LiteralPath $TargetOutDir) {
    throw "STOP [2/4 output]: output folder already exists (refusing to overwrite): $TargetOutDir"
}
$normCap = $CaptureDirFull.TrimEnd('\', '/').ToLowerInvariant()
$normOut = [System.IO.Path]::GetFullPath($TargetOutDir).TrimEnd('\', '/').ToLowerInvariant()
if ($normOut -eq $normCap) {
    throw "STOP [2/4 output]: output folder must be a NEW subfolder, not the original capture folder"
}
New-Item -ItemType Directory -Force -Path $TargetOutDir | Out-Null
Write-Host "  OUTPUT_DIR=$TargetOutDir"

$ManifestPath = Join-Path $CaptureDirFull 'manifest.json'
$RegReportPath = Join-Path $TargetOutDir 'registration-report.json'
$ValManifestPath = Join-Path $TargetOutDir 'manifest.validated.json'

Write-Host "[3/4] Running noise-aware registration verification (verify_tiles.py)..."
$VerRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
    $VerifyScript, $ManifestPath,
    '--calib-report', $CalibReport,
    '--fail-zncc', ([string]$FailZncc),
    '--fail-t', ([string]$FailT),
    '--report', $RegReportPath
) -StreamOutput
$VerRc = $VerRes.ExitCode
if (-not (Test-Path -LiteralPath $RegReportPath)) {
    throw "STOP [3/4 verify_tiles.py]: registration-report.json not written (rc=$VerRc)"
}

$regObj = Get-Content -LiteralPath $RegReportPath -Raw | ConvertFrom-Json
$regVerdict = [string]$regObj.overall_verdict
$stitchManifest = $ManifestPath

if ($VerRc -eq 0 -and $regVerdict -eq 'PASS_ALL_SEAMS_EXACT_1TO1') {
    $PromRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
        $VerifyScript, $ManifestPath,
        '--calib-report', $CalibReport,
        '--fail-zncc', ([string]$FailZncc),
        '--fail-t', ([string]$FailT),
        '--report', $RegReportPath,
        '--write-validated-manifest', $ValManifestPath
    )
    if ($PromRes.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $ValManifestPath)) {
        $PromRes.Lines | ForEach-Object { Write-Host "  $_" }
        throw "STOP [3/4 promote manifest]: failed to write manifest.validated.json (rc=$($PromRes.ExitCode))"
    }
    $stitchManifest = $ValManifestPath
}

Write-Host "[4/4] Running 9152x6944 stitcher / diagnostic preview generator (stitch_4x2.py)..."
$StitchRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
    $StitchScript, $stitchManifest,
    '--registration-report', $RegReportPath,
    '--calib-report', $CalibReport,
    '--out-dir', $TargetOutDir
) -StreamOutput
$StitchRc = $StitchRes.ExitCode

$SummaryTxtPath = Join-Path $TargetOutDir 'stitch-summary.txt'
$SummaryJsonPath = Join-Path $TargetOutDir 'stitch-summary.json'
if (Test-Path -LiteralPath $SummaryTxtPath) {
    Write-Host ""
    Write-Host "=== Re-verification & stitch summary ==="
    Get-Content -LiteralPath $SummaryTxtPath -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
}

$stitchStatus = 'UNKNOWN'
if (Test-Path -LiteralPath $SummaryJsonPath) {
    $stObj = Get-Content -LiteralPath $SummaryJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $stitchStatus = [string]$stObj.stitch_status
}

Write-Host ""
Write-Host "ORIGINAL_CAPTURE_DIR=$CaptureDirFull (untouched)"
Write-Host "REVERIFY_OUT_DIR=$TargetOutDir"
Write-Host "REGISTRATION_VERDICT=$regVerdict"
Write-Host "STITCH_STATUS=$stitchStatus"

if ($stitchStatus -eq 'ABORTED_REGISTRATION_FAIL') {
    throw "STOP [4/4 registration failed]: verdict=$regVerdict stitch_status=$stitchStatus (rc=$StitchRc); inspect $SummaryTxtPath and diagnostic preview in $TargetOutDir"
}
if ($StitchRc -ne 0) {
    throw "STOP [4/4 stitch/save error, not a registration result]: verdict=$regVerdict stitch_status=$stitchStatus (rc=$StitchRc); no stitched image was kept. The capture in $CaptureDirFull is complete, do not capture again: fix the error printed above (for example free disk space) and run tools\reverify-tiles-4x2.ps1 -CaptureDir on it"
}
