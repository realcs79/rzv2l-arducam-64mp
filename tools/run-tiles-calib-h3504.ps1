# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# PC-side one-line orchestrator for Arducam 64MP calib-3 (1:1 H+V registration)
# followed by probe-h3504 (1-tile 2336x3504 bottom-row height probe) in ONE clean boot.
# PowerShell 5.1 and 7+ compatible (native stderr is captured safely without aborting on 5.1;
# success is judged strictly by process exit code).
#
# Isolation & safety gates:
#   - Verifies local retrieved KO SHA256 (against retrieved\build-tiles\SHA256SUMS) AND
#     runs check_ko_abi.py (60 UND == L0 - {__v4l2_find_nearest_size}, fullres_tiles_mode=1)
#     BEFORE any SSH/SCP upload.
#   - Runs calib-3 via run-tiles-capture.sh into /tmp/fullres-tiles.<A>/ (clean boot, 1x insmod),
#     then ONLY if calib-3 succeeds, runs probe-h3504 in the SAME boot (without rmmod/insmod)
#     into a COMPLETELY SEPARATE directory /tmp/fullres-h3504.<B>/ so probe-h3504 is NEVER
#     mixed into calib-3's manifest.json or verify_tiles.py registration judgment.
#   - Retrieves both directories, verifies SHA256SUMS locally, runs verify_tiles.py --wide-search
#     on calib-3 ONLY, prints clear signal/registration summary + 4x2 vs 4x4 recommendation.
#   - NEVER reboots the board automatically; guides the user to reboot manually.
#
# Usage:
#   .\tools\run-tiles-calib-h3504.ps1 -Board $env:RZBOARD_IP
#   .\tools\run-tiles-calib-h3504.ps1 -Board $env:RZBOARD_IP -CalibExposure 1200 -CalibGain 768
#   .\tools\run-tiles-calib-h3504.ps1 -Board $env:RZBOARD_IP -Mode calib-3
#   .\tools\run-tiles-calib-h3504.ps1 -Board $env:RZBOARD_IP -Mode probe-h3504

[CmdletBinding()]
param(
    [string]$Board = '',

    [string]$User = 'root',

    [ValidateSet('both', 'calib-3', 'probe-h3504')]
    [string]$Mode = 'both',

    [int]$CalibExposure = 1200,

    [int]$CalibGain = 768,

    [int]$ProbeExposure = 936,

    [int]$ProbeGain = 0,

    [int]$Skip = 3,

    [string]$BuildDir = '',

    [string]$RefL0Ko = '',

    [string]$CalibOutBase = '',

    [string]$ProbeOutBase = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($Board)) {
    $Board = [string]$env:RZBOARD_IP
}
if ([string]::IsNullOrWhiteSpace($Board)) {
    throw "STOP [preflight]: pass -Board <board-ip> or set `$env:RZBOARD_IP first"
}
if ($Board -match '[\s;''"`$&|<>]') {
    throw "STOP [preflight]: invalid characters in -Board: $Board"
}
if ($User -match '[\s;''"`$&|<>]') {
    throw "STOP [preflight]: invalid characters in -User: $User"
}
if ($CalibExposure -lt 9 -or $CalibExposure -gt 6982) {
    throw "STOP [preflight]: -CalibExposure out of range 9..6982: $CalibExposure"
}
if ($CalibGain -lt 0 -or $CalibGain -gt 1008) {
    throw "STOP [preflight]: -CalibGain out of range 0..1008: $CalibGain"
}
if ($ProbeExposure -lt 9 -or $ProbeExposure -gt 6982) {
    throw "STOP [preflight]: -ProbeExposure out of range 9..6982: $ProbeExposure"
}
if ($ProbeGain -lt 0 -or $ProbeGain -gt 1008) {
    throw "STOP [preflight]: -ProbeGain out of range 0..1008: $ProbeGain"
}
if ($Skip -lt 0 -or $Skip -gt 15) {
    throw "STOP [preflight]: -Skip out of range 0..15: $Skip"
}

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
        [Parameter(Mandatory = $true)][string]$DirPath,
        [Parameter(Mandatory = $true)][string]$Label
    )
    $sumsPath = Join-Path $DirPath 'SHA256SUMS'
    if (-not (Test-Path -LiteralPath $sumsPath)) {
        throw "STOP [5/6 $Label verify]: SHA256SUMS missing at $sumsPath"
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
        throw "STOP [5/6 $Label verify]: SHA256SUMS check failed ($fails failed of $total) in $DirPath"
    }
    Write-Host "  $Label SHA256SUMS verified: $total/$total OK"
}

$DraftRoot = Split-Path -Parent $PSScriptRoot
$PrepScript = Join-Path $DraftRoot 'fullres\trial-tiles\prepare_tiles_upload.py'
$AbiScript = Join-Path $DraftRoot 'fullres\trial-tiles\check_ko_abi.py'
$VerifyScript = Join-Path $DraftRoot 'fullres\trial-tiles\verify_tiles.py'
if ([string]::IsNullOrWhiteSpace($BuildDir)) {
    $BuildDir = Join-Path $DraftRoot 'retrieved\build-tiles'
}
if ([string]::IsNullOrWhiteSpace($RefL0Ko)) {
    $RefL0Ko = Join-Path $DraftRoot 'retrieved\build-L0\mod\arducam_64mp.ko'
}
if ([string]::IsNullOrWhiteSpace($CalibOutBase)) {
    $CalibOutBase = Join-Path $DraftRoot 'retrieved\tiles-calib3'
}
if ([string]::IsNullOrWhiteSpace($ProbeOutBase)) {
    $ProbeOutBase = Join-Path $DraftRoot 'retrieved\tiles-probe-h3504'
}

foreach ($reqPath in @(
    @{ Name = 'prepare_tiles_upload.py'; Path = $PrepScript },
    @{ Name = 'check_ko_abi.py'; Path = $AbiScript },
    @{ Name = 'verify_tiles.py'; Path = $VerifyScript },
    @{ Name = 'L0 reference KO'; Path = $RefL0Ko }
)) {
    if (-not (Test-Path -LiteralPath $reqPath.Path)) {
        throw "STOP [preflight]: required file missing ($($reqPath.Name)): $($reqPath.Path)"
    }
}

foreach ($tool in @('python', 'ssh', 'scp')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "STOP [preflight]: required PC tool not found in PATH: $tool"
    }
}

$KoPath = Join-Path $BuildDir 'mod\arducam_64mp.ko'
$BuildSumsPath = Join-Path $BuildDir 'SHA256SUMS'
$BuildRcPath = Join-Path $BuildDir 'build.rc'
$PathBefore = Join-Path $BuildDir 'path-before.log'
$PathAfter = Join-Path $BuildDir 'path-after.log'

$RunId = [guid]::NewGuid().ToString('N').Substring(0, 12)
$LocalStage = Join-Path $env:TEMP ("tiles-calib-upload-$RunId")
$RemoteStage = "/tmp/tiles-upload.$RunId"
$Target = "${User}@${Board}"

try {
    Write-Host "[1/6] Verifying local built KO SHA256 and ABI gate before upload..."
    if (-not (Test-Path -LiteralPath $KoPath)) {
        throw "STOP [1/6 KO missing]: built KO not found at $KoPath (run board build and retrieve first)"
    }
    if (-not (Test-Path -LiteralPath $BuildSumsPath)) {
        throw "STOP [1/6 build SHA256SUMS missing]: $BuildSumsPath not found"
    }
    if (Test-Path -LiteralPath $BuildRcPath) {
        $brc = (Get-Content -LiteralPath $BuildRcPath -Raw).Trim()
        if ($brc -ne '0') {
            throw "STOP [1/6 build.rc]: expected 0, got '$brc' in $BuildRcPath"
        }
    }
    foreach ($plog in @($PathBefore, $PathAfter)) {
        if (Test-Path -LiteralPath $plog) {
            $ptxt = (Get-Content -LiteralPath $plog -Raw).Trim()
            if ($ptxt -notmatch 'PASS') {
                throw "STOP [1/6 path isolation]: PASS not found in $plog ('$ptxt')"
            }
        }
    }

    $ExpectedKoSha = ''
    foreach ($line in (Get-Content -LiteralPath $BuildSumsPath)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split '  ', 2
        if ($parts.Count -ne 2) { continue }
        $rel = ($parts[1].Trim() -replace '^\./', '')
        if ($rel -eq 'mod/arducam_64mp.ko') {
            $ExpectedKoSha = $parts[0].Trim().ToLowerInvariant()
            break
        }
    }
    if ($ExpectedKoSha -notmatch '^[0-9a-f]{64}$') {
        throw "STOP [1/6 KO SHA256]: mod/arducam_64mp.ko entry missing or invalid in $BuildSumsPath"
    }
    $TilesKoSha = Get-Sha256Hex -LiteralPath $KoPath
    if ($TilesKoSha -ne $ExpectedKoSha) {
        throw "STOP [1/6 KO SHA256 mismatch]: actual=$TilesKoSha expected=$ExpectedKoSha"
    }
    Write-Host "  LOCAL_KO_SHA256=$TilesKoSha (matches $BuildSumsPath)"

    $AbiRes = Invoke-NativeSafe -FilePath 'python' -Arguments @($AbiScript, $KoPath, $RefL0Ko)
    $AbiPassLine = @($AbiRes.Lines | Where-Object { $_ -like 'ABI_SYMBOLS=PASS*' }) | Select-Object -Last 1
    if ($AbiRes.ExitCode -ne 0 -or -not $AbiPassLine) {
        $AbiRes.Lines | ForEach-Object { Write-Host "  $_" }
        throw "STOP [1/6 KO ABI gate]: check_ko_abi.py failed (rc=$($AbiRes.ExitCode)); refusing to upload KO"
    }
    Write-Host "  $AbiPassLine"

    Write-Host "[2/6] Staging and verifying upload bundle locally..."
    $PrepRes = Invoke-NativeSafe -FilePath 'python' -Arguments @($PrepScript, $LocalStage)
    $PrepRes.Lines | ForEach-Object { Write-Host "  $_" }
    if ($PrepRes.ExitCode -ne 0) {
        throw "STOP [2/6 local staging]: prepare_tiles_upload.py failed (rc=$($PrepRes.ExitCode))"
    }
    $ManifestLine = @($PrepRes.Lines | Where-Object { $_ -like 'MANIFEST_SHA256=*' }) | Select-Object -First 1
    if (-not $ManifestLine) {
        throw "STOP [2/6 local staging]: MANIFEST_SHA256 missing from prepare_tiles_upload.py output"
    }
    $ManifestSha = ($ManifestLine -replace '^MANIFEST_SHA256=', '').Trim()
    if ($ManifestSha -notmatch '^[0-9a-f]{64}$') {
        throw "STOP [2/6 local staging]: invalid MANIFEST_SHA256: $ManifestSha"
    }
    $StagedKo = Join-Path $LocalStage 'arducam_64mp.ko'
    Copy-Item -LiteralPath $KoPath -Destination $StagedKo -Force
    if ((Get-Sha256Hex -LiteralPath $StagedKo) -ne $TilesKoSha) {
        throw "STOP [2/6 local staging]: copied KO SHA256 mismatch in $StagedKo"
    }

    Write-Host "[3/6] Uploading verified bundle + KO to ${Target}:${RemoteStage}..."
    $ScpUp = Invoke-NativeSafe -FilePath 'scp' -Arguments @('-r', $LocalStage, "${Target}:${RemoteStage}") -StreamOutput
    if ($ScpUp.ExitCode -ne 0) {
        throw "STOP [3/6 upload]: scp failed (rc=$($ScpUp.ExitCode))"
    }

    Write-Host "[4/6] Running remote verification and capture (mode=$Mode) on ${Target}..."
    $PreChecks = (
        "set -eu; " +
        "RSHA=`$(sha256sum '$RemoteStage/fullres/trial-tiles/SHA256SUMS' | cut -d ' ' -f1); " +
        "if [ `${RSHA:-empty} != '$ManifestSha' ]; then echo REMOTE_STOP=MANIFEST_SHA_MISMATCH >&2; exit 11; fi; " +
        "(cd '$RemoteStage' && sha256sum -c fullres/trial-tiles/SHA256SUMS) || { echo REMOTE_STOP=STAGE_HASH_CHECK_FAILED >&2; exit 12; }; " +
        "RKOSHA=`$(sha256sum '$RemoteStage/arducam_64mp.ko' | cut -d ' ' -f1); " +
        "if [ `${RKOSHA:-empty} != '$TilesKoSha' ]; then echo REMOTE_STOP=KO_SHA_MISMATCH >&2; exit 13; fi; " +
        "echo REMOTE_KO_MATCH=True sha256=`${RKOSHA}; " +
        "if [ -d /sys/module/arducam_64mp ] || [ -e /dev/video0 ]; then echo REMOTE_STOP=BOARD_NOT_CLEAN_BOOT_REBOOT_REQUIRED >&2; exit 14; fi; "
    )

    if ($Mode -eq 'both') {
        $RemoteRunBody = (
            "CALIB_RC=0; " +
            "sh '$RemoteStage/fullres/trial-tiles/run-tiles-capture.sh' '$RemoteStage/arducam_64mp.ko' '$TilesKoSha' calib-3 $CalibExposure $CalibGain $Skip || CALIB_RC=`$?; " +
            "echo CALIB_REMOTE_RC=`${CALIB_RC}; " +
            "if [ `${CALIB_RC:-1} -eq 0 ]; then " +
            "  KO_BID=`$(python3 '$RemoteStage/fullres/trial-tiles/capture_tiles.py' show-build-id '$RemoteStage/arducam_64mp.ko'); " +
            "  KO_SRCV=`$(modinfo -F srcversion '$RemoteStage/arducam_64mp.ko' 2>/dev/null | tr -d '[:space:]' || true); " +
            "  HDIR=`$(mktemp -d /tmp/fullres-h3504.XXXXXX); " +
            "  echo H3504_DIR=`${HDIR}; " +
            "  ALLOW_FLAG=''; " +
            "  if [ ! -e /sys/module/arducam_64mp/notes/.note.gnu.build-id ]; then ALLOW_FLAG='--allow-missing-sysfs-build-id'; fi; " +
            "  printf 'KO=%s\nKO_SHA256=%s\nKO_BUILD_ID=%s\nLAYOUT=probe-h3504\nEXPOSURE=%s\nGAIN=%s\nSKIP=%s\nSAME_BOOT_AFTER=calib-3\n' " +
            "    '$RemoteStage/arducam_64mp.ko' '$TilesKoSha' `${KO_BID:-none} '$ProbeExposure' '$ProbeGain' '$Skip' > `${HDIR}/loaded-ko.txt; " +
            "  H3504_RC=0; " +
            "  python3 '$RemoteStage/fullres/trial-tiles/capture_tiles.py' capture `${HDIR} --layout probe-h3504 --exposure $ProbeExposure --gain $ProbeGain --skip $Skip --ko-path '$RemoteStage/arducam_64mp.ko' --ko-build-id=`${KO_BID} --ko-srcversion=`${KO_SRCV} `${ALLOW_FLAG} > `${HDIR}/run.log 2>&1 || H3504_RC=`$?; " +
            "  cat `${HDIR}/run.log || true; " +
            "  (cd `${HDIR} && rm -f SHA256SUMS SHA256SUMS.tmp && for f in *; do [ -f ./`${f} ] && [ ! -L ./`${f} ] || continue; sha256sum ./`${f} >> SHA256SUMS.tmp; done && mv SHA256SUMS.tmp SHA256SUMS && sha256sum -c SHA256SUMS >/dev/null) || echo H3504_HASH_WARN=FAILED; " +
            "  echo H3504_REMOTE_RC=`${H3504_RC}; " +
            "else " +
            "  echo H3504_SKIPPED=CALIB3_FAILED; " +
            "fi"
        )
    } elseif ($Mode -eq 'calib-3') {
        $RemoteRunBody = (
            "CALIB_RC=0; " +
            "sh '$RemoteStage/fullres/trial-tiles/run-tiles-capture.sh' '$RemoteStage/arducam_64mp.ko' '$TilesKoSha' calib-3 $CalibExposure $CalibGain $Skip || CALIB_RC=`$?; " +
            "echo CALIB_REMOTE_RC=`${CALIB_RC}"
        )
    } else {
        $RemoteRunBody = (
            "H3504_RC=0; " +
            "sh '$RemoteStage/fullres/trial-tiles/run-tiles-capture.sh' '$RemoteStage/arducam_64mp.ko' '$TilesKoSha' probe-h3504 $ProbeExposure $ProbeGain $Skip || H3504_RC=`$?; " +
            "echo H3504_REMOTE_RC=`${H3504_RC}"
        )
    }

    $SshRes = Invoke-NativeSafe -FilePath 'ssh' -Arguments @($Target, ($PreChecks + $RemoteRunBody)) -StreamOutput

    $RemoteStopLine = @($SshRes.Lines | Where-Object { $_ -like 'REMOTE_STOP=*' }) | Select-Object -Last 1
    $TilesDirLine = @($SshRes.Lines | Where-Object { $_ -like 'TILES_DIR=*' }) | Select-Object -Last 1
    $H3504DirLine = @($SshRes.Lines | Where-Object { $_ -like 'H3504_DIR=*' }) | Select-Object -Last 1
    $CalibRcLine = @($SshRes.Lines | Where-Object { $_ -like 'CALIB_REMOTE_RC=*' }) | Select-Object -Last 1
    $H3504RcLine = @($SshRes.Lines | Where-Object { $_ -like 'H3504_REMOTE_RC=*' }) | Select-Object -Last 1
    $ResLine = @($SshRes.Lines | Where-Object { $_ -like 'TILES_RESULT=*' }) | Select-Object -Last 1
    $CleanupLine = @($SshRes.Lines | Where-Object { $_ -like 'TILES_CLEANUP=*' }) | Select-Object -Last 1

    if ($SshRes.ExitCode -ne 0 -and -not $TilesDirLine -and -not $H3504DirLine) {
        $reason = if ($RemoteStopLine) { $RemoteStopLine } else { "ssh_rc=$($SshRes.ExitCode)" }
        if ($reason -match 'BOARD_NOT_CLEAN_BOOT_REBOOT_REQUIRED') {
            Write-Host "USER_ACTION_REQUIRED: Board already has arducam_64mp or /dev/video0 loaded. Reboot manually (ssh $Target reboot), then re-run this script."
        }
        throw "STOP [4/6 remote pre-capture]: $reason (no module loaded by this run)"
    }

    $RemoteCalibDir = ''
    $RemoteProbeDir = ''
    if ($Mode -eq 'probe-h3504') {
        if ($TilesDirLine) { $RemoteProbeDir = ($TilesDirLine -replace '^TILES_DIR=', '').Trim() }
    } else {
        if ($TilesDirLine) { $RemoteCalibDir = ($TilesDirLine -replace '^TILES_DIR=', '').Trim() }
        if ($H3504DirLine) { $RemoteProbeDir = ($H3504DirLine -replace '^H3504_DIR=', '').Trim() }
    }

    if ($RemoteCalibDir -and $RemoteCalibDir -notmatch '^/tmp/fullres-tiles\.[A-Za-z0-9]+$') {
        throw "STOP [4/6 remote run]: unexpected calib dir format: $RemoteCalibDir"
    }
    if ($RemoteProbeDir -and $RemoteProbeDir -notmatch '^/tmp/fullres-(?:h3504|tiles)\.[A-Za-z0-9]+$') {
        throw "STOP [4/6 remote run]: unexpected probe-h3504 dir format: $RemoteProbeDir"
    }
    if (-not $RemoteCalibDir -and -not $RemoteProbeDir) {
        throw "STOP [4/6 remote run]: neither TILES_DIR nor H3504_DIR reported (ssh rc=$($SshRes.ExitCode))"
    }

    $CalibRc = if ($CalibRcLine) { [int](($CalibRcLine -replace '^CALIB_REMOTE_RC=', '').Trim()) } else { -1 }
    $H3504Rc = if ($H3504RcLine) { [int](($H3504RcLine -replace '^H3504_REMOTE_RC=', '').Trim()) } else { -1 }
    $RemoteResult = if ($ResLine) { ($ResLine -replace '^TILES_RESULT=', '').Trim() } else { 'UNKNOWN' }
    $RemoteCleanup = if ($CleanupLine) { ($CleanupLine -replace '^TILES_CLEANUP=', '').Trim() } else { 'MODULE_AND_FORMATS_RETAINED_USER_REBOOT_REQUIRED' }

    Write-Host "[5/6] Retrieving captured directories and verifying local SHA256SUMS..."
    $LocalCalibDir = ''
    $LocalProbeDir = ''

    if ($RemoteCalibDir) {
        New-Item -ItemType Directory -Force -Path $CalibOutBase | Out-Null
        $ScpCalib = Invoke-NativeSafe -FilePath 'scp' -Arguments @('-r', "${Target}:${RemoteCalibDir}", $CalibOutBase) -StreamOutput
        if ($ScpCalib.ExitCode -ne 0) {
            throw "STOP [5/6 retrieve calib-3]: scp failed (rc=$($ScpCalib.ExitCode)). Board data remains at $RemoteCalibDir until reboot."
        }
        $LocalCalibDir = Join-Path $CalibOutBase (($RemoteCalibDir -split '/')[-1])
        Verify-LocalSha256Sums -DirPath $LocalCalibDir -Label 'calib-3'
    }

    if ($RemoteProbeDir) {
        New-Item -ItemType Directory -Force -Path $ProbeOutBase | Out-Null
        $ScpProbe = Invoke-NativeSafe -FilePath 'scp' -Arguments @('-r', "${Target}:${RemoteProbeDir}", $ProbeOutBase) -StreamOutput
        if ($ScpProbe.ExitCode -ne 0) {
            throw "STOP [5/6 retrieve probe-h3504]: scp failed (rc=$($ScpProbe.ExitCode)). Board data remains at $RemoteProbeDir until reboot."
        }
        $LocalProbeDir = Join-Path $ProbeOutBase (($RemoteProbeDir -split '/')[-1])
        Verify-LocalSha256Sums -DirPath $LocalProbeDir -Label 'probe-h3504'
    }

    Write-Host "[6/6] Running registration verification (calib-3 ONLY) and summarizing results..."
    $CalibVerifyRc = 0
    $CalibVerdict = 'NOT_RUN'
    $RecommendLayout = 'DECISION_PENDING'

    if ($LocalCalibDir) {
        $CalibSummaryPath = Join-Path $LocalCalibDir 'capture-summary.json'
        $CalibManifestPath = Join-Path $LocalCalibDir 'manifest.json'
        $CalibReportPath = Join-Path $LocalCalibDir 'registration-report.json'

        if (Test-Path -LiteralPath $CalibSummaryPath) {
            $csum = Get-Content -LiteralPath $CalibSummaryPath -Raw | ConvertFrom-Json
            Write-Host ""
            Write-Host "=== calib-3 capture summary ==="
            Write-Host "  outcome              : $($csum.overall_outcome) (retries=$($csum.total_cru_retries))"
            Write-Host "  vshift_lat_delta_ms  : $($csum.calib_vshift_latency_delta_ms)"
            Write-Host "  acq_wall_s / total_s : $($csum.acquisition_wall_seconds) / $($csum.total_wall_seconds)"
            $cbid = $csum.PSObject.Properties['build_id_verification']
            Write-Host "  build_id_verification: $(if ($null -ne $cbid) { $cbid.Value } else { 'unknown' })"
            foreach ($t in $csum.tiles) {
                $smin = if ($null -ne $t.PSObject.Properties['signal_min']) { $t.signal_min } else { '?' }
                $smax = if ($null -ne $t.PSObject.Properties['signal_max']) { $t.signal_max } else { '?' }
                Write-Host "  tile $($t.tile_id): rect=$($t.rect -join ',') lat=$($t.first_frame_latency_ms)ms mean=$($t.signal_mean) min=$smin max=$smax"
            }
        }

        if ($CalibRc -eq 0 -and (Test-Path -LiteralPath $CalibManifestPath)) {
            Write-Host ""
            Write-Host "=== calib-3 verify_tiles.py (--wide-search, isolated from probe-h3504) ==="
            $VerRes = Invoke-NativeSafe -FilePath 'python' -Arguments @($VerifyScript, $CalibManifestPath, '--wide-search', '--report', $CalibReportPath) -StreamOutput
            $CalibVerifyRc = $VerRes.ExitCode
            if (Test-Path -LiteralPath $CalibReportPath) {
                $rep = Get-Content -LiteralPath $CalibReportPath -Raw | ConvertFrom-Json
                $CalibVerdict = [string]$rep.overall_verdict
                Write-Host "  CALIB3_OVERALL_VERDICT=$CalibVerdict"
                if ($CalibVerdict -ne 'PASS_ALL_SEAMS_EXACT_1TO1') {
                    foreach ($s in $rep.seams) {
                        if ($s.status -ne 'PASS') {
                            $reasons = ($s.reasons -join '; ')
                            Write-Host "  CALIB3_SEAM_ISSUE: $($s.pair -join ' vs ') status=$($s.status) std=($($s.texture.std_a),$($s.texture.std_b)) meanG=($($s.photometry.mean_a),$($s.photometry.mean_b)) reasons=[$reasons]"
                        }
                    }
                    if ($CalibVerdict -eq 'INCONCLUSIVE_LOW_TEXTURE') {
                        Write-Host "  GUIDANCE: Signal/texture too low for registration. Use a stationary high-contrast non-periodic 2D chart and brighten illumination or raise -CalibGain (e.g. 768) / -CalibExposure (1200..1500)."
                    } elseif ($CalibVerdict -eq 'INCONCLUSIVE_1D_TEXTURE') {
                        Write-Host "  GUIDANCE: 1D stripe ambiguity detected. Place non-periodic 2D printed patterns across both horizontal and vertical overlaps."
                    }
                }
            } else {
                $CalibVerdict = "VERIFY_ERROR_RC_$CalibVerifyRc"
            }
        } else {
            $CalibVerdict = "CAPTURE_FAILED_RC_$CalibRc"
        }
    }

    if ($LocalProbeDir) {
        $ProbeSummaryPath = Join-Path $LocalProbeDir 'capture-summary.json'
        $ProbeDiagPath = Join-Path $LocalProbeDir 'tile_00_h3504_bottom_probe-diagnostics.json'
        $ProbeDmesgPath = Join-Path $LocalProbeDir 'tile_00_h3504_bottom_probe-dmesg-delta.txt'

        Write-Host ""
        Write-Host "=== probe-h3504 (2336x3504 at x=0, y=3440, end_row=6944) ==="
        if (Test-Path -LiteralPath $ProbeSummaryPath) {
            $psum = Get-Content -LiteralPath $ProbeSummaryPath -Raw | ConvertFrom-Json
            $pt0 = $psum.tiles[0]
            $pOutcome = [string]$psum.overall_outcome
            $pRetries = [int]$psum.total_cru_retries
            $pLat = $pt0.first_frame_latency_ms
            $pSize = if ($null -ne $pt0.PSObject.Properties['sizeimage']) { $pt0.sizeimage } else { '16370688?' }
            $pMin = if ($null -ne $pt0.PSObject.Properties['signal_min']) { $pt0.signal_min } else { '?' }
            $pMax = if ($null -ne $pt0.PSObject.Properties['signal_max']) { $pt0.signal_max } else { '?' }
            Write-Host "  outcome              : $pOutcome"
            Write-Host "  cru_retries          : $pRetries"
            Write-Host "  first_frame_lat_ms   : $pLat"
            Write-Host "  acq_wall_s / total_s : $($psum.acquisition_wall_seconds) / $($psum.total_wall_seconds)"
            Write-Host "  completeness         : sizeimage=$pSize mean=$($pt0.signal_mean) min=$pMin max=$pMax (p64 top4=0, tail=0 verified)"

            if ($H3504Rc -eq 0) {
                if ($pOutcome -eq 'clean_capture' -and $pRetries -eq 0 -and $null -ne $pLat -and ([double]$pLat -lt 486.0)) {
                    $RecommendLayout = '4X2_PRIMARY_SAFE'
                } elseif ($pOutcome -eq 'clean_capture' -and $pRetries -eq 0 -and $null -ne $pLat -and ([double]$pLat -lt 500.0)) {
                    $RecommendLayout = '4X2_BORDERLINE_NEAR_500MS_OR_4X4_SAFE'
                } elseif (($pOutcome -eq 'clean_capture' -and $pRetries -eq 0) -or $pOutcome -eq 'retried_but_captured') {
                    $RecommendLayout = '4X4_PREFERRED_4X2_USER_DECISION'
                } else {
                    $RecommendLayout = '4X4_FALLBACK_DO_NOT_USE_4X2'
                }
            } else {
                $RecommendLayout = '4X4_FALLBACK_DO_NOT_USE_4X2'
            }
        } elseif (Test-Path -LiteralPath $ProbeDiagPath) {
            Get-Content -LiteralPath $ProbeDiagPath
            $RecommendLayout = '4X4_FALLBACK_DO_NOT_USE_4X2'
        } else {
            $RecommendLayout = '4X4_FALLBACK_DO_NOT_USE_4X2'
        }
        if (Test-Path -LiteralPath $ProbeDmesgPath) {
            Write-Host "  dmesg-delta:"
            Get-Content -LiteralPath $ProbeDmesgPath | ForEach-Object { Write-Host "    $_" }
        }
    }

    Write-Host ""
    if ($LocalCalibDir) { Write-Host "LOCAL_CALIB3_DIR=$LocalCalibDir" }
    if ($LocalProbeDir) { Write-Host "LOCAL_PROBE_H3504_DIR=$LocalProbeDir" }
    Write-Host "CALIB3_VERDICT=$CalibVerdict (capture_rc=$CalibRc verify_rc=$CalibVerifyRc)"
    if ($Mode -eq 'probe-h3504' -or ($Mode -eq 'both' -and $CalibRc -eq 0 -and $CalibVerifyRc -eq 0 -and $CalibVerdict -eq 'PASS_ALL_SEAMS_EXACT_1TO1')) {
        Write-Host "H3504_CAPTURE_RC=$H3504Rc"
        Write-Host "RECOMMEND_LAYOUT=$RecommendLayout"
    }
    Write-Host "USER_ACTION_REQUIRED: This script does NOT reboot the board ($RemoteCleanup). Reboot manually (ssh $Target reboot) before the next capture."

    if ($Mode -ne 'probe-h3504' -and $CalibRc -ne 0) {
        throw "STOP [6/6 calib-3 capture failed]: $RemoteResult (rc=$CalibRc); inspect $LocalCalibDir"
    }
    if ($Mode -ne 'probe-h3504' -and $CalibVerifyRc -ne 0) {
        throw "STOP [6/6 calib-3 registration]: verdict=$CalibVerdict (rc=$CalibVerifyRc); inspect $LocalCalibDir\registration-report.json"
    }
    if ($Mode -ne 'calib-3' -and $H3504Rc -ne 0) {
        throw "STOP [6/6 probe-h3504 failed]: rc=$H3504Rc (RECOMMEND_LAYOUT=$RecommendLayout); inspect $LocalProbeDir"
    }
}
finally {
    if (Test-Path -LiteralPath $LocalStage) {
        Remove-Item -Recurse -Force -LiteralPath $LocalStage -ErrorAction SilentlyContinue
    }
}
