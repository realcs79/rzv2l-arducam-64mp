# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
#
# PC-side one-line end-to-end runner for `rzcam-still --tiles auto` (9152x6944 4x2):
#   [1/6] Verify built multi-ROI tiles KO (SHA256 + check_ko_abi.py) and calib-3 build-id match
#   [2/6] Stage hash-verified rzcam/ + capture_tiles.py + tiles KO locally
#   [3/6] Upload bundle to board /tmp/rzcam-tiles-stage.<id> (SSH/SCP call 1/3)
#   [4/6] On board (SSH/SCP call 2/3, job detached from SSH; reconnects if dropped): verify hashes, install rzcam + tiles-tools + ko-tiles
#         STRICTLY inside /home/root/rzcam/ (never touches /boot or /lib/modules), and run
#         `/home/root/rzcam/rzcam-still --tiles auto --tiles-layout 4x2 --exposure E --gain G --skip S`
#         (refuses to mix with baseline KO; guides manual reboot if baseline KO is loaded)
#   [5/6] Retrieve /tmp/rzcam-tiles.<id> to retrieved\rzcam-tiles\<leaf>\ + verify SHA256SUMS (call 3/3)
#   [6/6] On PC: run verify_tiles.py (--calib-report build-id match) + stitch_4x2.py
#         (9152x6944 RAW, full color PNG, preview JPG, or FAILED diagnostic preview + Korean summary)
#
# PowerShell 5.1 and 7+ compatible (no double quotes inside remote SSH command).
# NEVER reboots the board automatically; guides the user to reboot cleanly before/after.
#
# Usage (after rebooting board cleanly):
#   powershell -NoProfile -ExecutionPolicy Bypass -File "...\tools\run-rzcam-tiles-auto.ps1" -Board $env:RZBOARD_IP
#   With focus (AF overlay boot): add -Autofocus or -LensPosition 448
# If the connection drops, run the printed RESUME_COMMAND (-Resume <id>): it only waits and retrieves.

[CmdletBinding()]
param(
    [string]$Board = '',

    [string]$User = 'root',

    [int]$Exposure = 1200,

    [int]$Gain = 640,

    [int]$Skip = 3,

    # Focus (AF overlay boot only; use one): hold this lens position 0..1023, or search once before the tiles
    [int]$LensPosition = -1,

    [switch]$Autofocus,

    [string]$Layout = '4x2',

    [string]$BuildDir = '',

    [string]$RefL0Ko = '',

    [string]$CalibReport = '',

    [string]$OutBase = '',

    # Run id printed in RESUME_COMMAND: no upload, no new capture
    [string]$Resume = '',

    [int]$ReconnectMinutes = 15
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
if ($Layout -notin @('4x2', '4x2-doc', '4x4')) {
    throw "STOP [preflight]: unsupported -Layout '$Layout' (use 4x2, 4x2-doc, or 4x4)"
}
if ($Exposure -lt 9 -or $Exposure -gt 6982) {
    throw "STOP [preflight]: -Exposure out of range 9..6982: $Exposure"
}
if ($Gain -lt 0 -or $Gain -gt 1008) {
    throw "STOP [preflight]: -Gain out of range 0..1008: $Gain"
}
if ($Skip -lt 0 -or $Skip -gt 15) {
    throw "STOP [preflight]: -Skip out of range 0..15: $Skip"
}
if ($PSBoundParameters.ContainsKey('LensPosition') -and ($LensPosition -lt 0 -or $LensPosition -gt 1023)) {
    throw "STOP [preflight]: -LensPosition out of range 0..1023: $LensPosition"
}
if ($Autofocus -and $LensPosition -ge 0) {
    throw "STOP [preflight]: use one of -LensPosition or -Autofocus"
}
$FocusArgs = if ($Autofocus) { ' --autofocus' } elseif ($LensPosition -ge 0) { " --lens-position $LensPosition" } else { '' }
if ($Resume -and $Resume -cnotmatch '^[0-9a-f]{12}$') {
    throw "STOP [preflight]: invalid -Resume id: $Resume"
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
$RzcamPrep = Join-Path $DraftRoot 'rzcam\prepare_upload.py'
$TilesSums = Join-Path $DraftRoot 'fullres\trial-tiles\SHA256SUMS'
$CapScript = Join-Path $DraftRoot 'fullres\trial-tiles\capture_tiles.py'
$AbiScript = Join-Path $DraftRoot 'fullres\trial-tiles\check_ko_abi.py'
$VerifyScript = Join-Path $DraftRoot 'fullres\trial-tiles\verify_tiles.py'
$StitchScript = Join-Path $DraftRoot 'fullres\trial-tiles\stitch_4x2.py'

if ([string]::IsNullOrWhiteSpace($BuildDir)) {
    $BuildDir = Join-Path $DraftRoot 'retrieved\build-tiles'
}
if ([string]::IsNullOrWhiteSpace($RefL0Ko)) {
    $RefL0Ko = Join-Path $DraftRoot 'retrieved\build-L0\mod\arducam_64mp.ko'
}
if ([string]::IsNullOrWhiteSpace($OutBase)) {
    $OutBase = Join-Path $DraftRoot 'retrieved\rzcam-tiles'
}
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
    @{ Name = 'rzcam/prepare_upload.py'; Path = $RzcamPrep },
    @{ Name = 'fullres/trial-tiles/SHA256SUMS'; Path = $TilesSums },
    @{ Name = 'capture_tiles.py'; Path = $CapScript },
    @{ Name = 'check_ko_abi.py'; Path = $AbiScript },
    @{ Name = 'verify_tiles.py'; Path = $VerifyScript },
    @{ Name = 'stitch_4x2.py'; Path = $StitchScript },
    @{ Name = 'L0 reference KO'; Path = $RefL0Ko }
)) {
    if (-not (Test-Path -LiteralPath $reqPath.Path)) {
        throw "STOP [preflight]: required file missing ($($reqPath.Name)): $($reqPath.Path)"
    }
}
if ([string]::IsNullOrWhiteSpace($CalibReport) -or -not (Test-Path -LiteralPath $CalibReport)) {
    throw "STOP [preflight]: passed calib-3 registration-report.json not found (pass -CalibReport)"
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

$RunId = if ($Resume) { $Resume } else { [guid]::NewGuid().ToString('N').Substring(0, 12) }
$LocalStage = Join-Path $env:TEMP ("rzcam-tiles-stage-$RunId")
$RemoteStage = "/tmp/rzcam-tiles-stage.$RunId"
$Target = "${User}@${Board}"
$SshOpts = @('-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4')
$ResumeCmd = "powershell -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Board $Board -User $User -Resume $RunId"
foreach ($optName in @('BuildDir', 'RefL0Ko', 'CalibReport', 'OutBase')) {
    if ($PSBoundParameters.ContainsKey($optName)) {
        $ResumeCmd += " -$optName `"$(([string]$PSBoundParameters[$optName]).TrimEnd('\'))`""
    }
}

try {
    Write-Host "[1/6] Verifying local tiles KO SHA256, ABI gate, and calib-3 build-id match..."
    if (-not (Test-Path -LiteralPath $KoPath)) {
        throw "STOP [1/6 KO missing]: built KO not found at $KoPath"
    }
    if (-not (Test-Path -LiteralPath $BuildSumsPath)) {
        throw "STOP [1/6 build SHA256SUMS missing]: $BuildSumsPath not found"
    }
    if (Test-Path -LiteralPath $BuildRcPath) {
        $brc = (Get-Content -LiteralPath $BuildRcPath -Raw).Trim()
        if ($brc -ne '0') {
            throw "STOP [1/6 build.rc]: expected 0, got '$brc'"
        }
    }
    foreach ($plog in @($PathBefore, $PathAfter)) {
        if (Test-Path -LiteralPath $plog) {
            $ptxt = (Get-Content -LiteralPath $plog -Raw).Trim()
            if ($ptxt -notmatch 'PASS') {
                throw "STOP [1/6 path isolation]: PASS not found in $plog"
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
        throw "STOP [1/6 KO SHA256]: mod/arducam_64mp.ko entry missing in $BuildSumsPath"
    }
    $TilesKoSha = Get-Sha256Hex -LiteralPath $KoPath
    if ($TilesKoSha -ne $ExpectedKoSha) {
        throw "STOP [1/6 KO SHA256 mismatch]: actual=$TilesKoSha expected=$ExpectedKoSha"
    }
    Write-Host "  LOCAL_KO_SHA256=$TilesKoSha"

    $AbiRes = Invoke-NativeSafe -FilePath 'python' -Arguments @($AbiScript, $KoPath, $RefL0Ko)
    $AbiPassLine = @($AbiRes.Lines | Where-Object { $_ -like 'ABI_SYMBOLS=PASS*' }) | Select-Object -Last 1
    if ($AbiRes.ExitCode -ne 0 -or -not $AbiPassLine) {
        $AbiRes.Lines | ForEach-Object { Write-Host "  $_" }
        throw "STOP [1/6 KO ABI gate]: check_ko_abi.py failed (rc=$($AbiRes.ExitCode)); refusing to upload KO"
    }
    Write-Host "  $AbiPassLine"
    if ($AbiPassLine -notmatch 'build_id=([0-9a-f]+)') {
        throw "STOP [1/6 KO build-id]: unable to parse build_id from $AbiPassLine"
    }
    $KoBuildId = $Matches[1]

    $calibObj = Get-Content -LiteralPath $CalibReport -Raw | ConvertFrom-Json
    if ([string]$calibObj.overall_verdict -ne 'PASS_ALL_SEAMS_EXACT_1TO1') {
        throw "STOP [1/6 calib-3 gate]: calib report did not pass ($($calibObj.overall_verdict))"
    }
    $calibBidProp = $calibObj.PSObject.Properties['module_build_id']
    $calibBid = if ($null -ne $calibBidProp -and $null -ne $calibBidProp.Value) { [string]$calibBidProp.Value } else { '' }
    if ($calibBid -ne $KoBuildId) {
        throw "STOP [1/6 calib-3 build-id mismatch]: calib=$calibBid != KO=$KoBuildId"
    }
    Write-Host "  CALIB3_GATE=PASS build_id=$calibBid"

    # Verify capture_tiles.py against fullres/trial-tiles/SHA256SUMS
    $ExpectedCapSha = ''
    foreach ($line in (Get-Content -LiteralPath $TilesSums)) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line -split '  ', 2
        if ($parts.Count -eq 2 -and $parts[1].Trim() -eq 'fullres/trial-tiles/capture_tiles.py') {
            $ExpectedCapSha = $parts[0].Trim().ToLowerInvariant()
            break
        }
    }
    $ActualCapSha = Get-Sha256Hex -LiteralPath $CapScript
    if ($ExpectedCapSha -notmatch '^[0-9a-f]{64}$' -or $ActualCapSha -ne $ExpectedCapSha) {
        throw "STOP [1/6 capture_tiles.py hash]: mismatch ($ActualCapSha != $ExpectedCapSha)"
    }

    Write-Host "[2/6] Staging hash-verified rzcam/, capture_tiles.py, and tiles KO locally..."
    $PrepRes = Invoke-NativeSafe -FilePath 'python' -Arguments @($RzcamPrep, $LocalStage)
    $PrepRes.Lines | ForEach-Object { Write-Host "  $_" }
    if ($PrepRes.ExitCode -ne 0) {
        throw "STOP [2/6 local staging]: rzcam/prepare_upload.py failed (rc=$($PrepRes.ExitCode))"
    }
    $ManifestLine = @($PrepRes.Lines | Where-Object { $_ -like 'MANIFEST_SHA256=*' }) | Select-Object -First 1
    if (-not $ManifestLine) {
        throw "STOP [2/6 local staging]: MANIFEST_SHA256 missing"
    }
    $RzcamManifestSha = ($ManifestLine -replace '^MANIFEST_SHA256=', '').Trim()
    if ($RzcamManifestSha -notmatch '^[0-9a-f]{64}$') {
        throw "STOP [2/6 local staging]: invalid MANIFEST_SHA256: $RzcamManifestSha"
    }

    $StagedTools = Join-Path $LocalStage 'tiles-tools'
    $StagedKoDir = Join-Path $LocalStage 'ko-tiles'
    New-Item -ItemType Directory -Force -Path $StagedTools, $StagedKoDir | Out-Null
    Copy-Item -LiteralPath $CapScript -Destination (Join-Path $StagedTools 'capture_tiles.py') -Force
    Copy-Item -LiteralPath $KoPath -Destination (Join-Path $StagedKoDir 'arducam_64mp.ko') -Force
    [System.IO.File]::WriteAllText((Join-Path $StagedKoDir 'arducam_64mp.ko.sha256'), "$TilesKoSha  arducam_64mp.ko`n", [System.Text.UTF8Encoding]::new($false))
    if ((Get-Sha256Hex -LiteralPath (Join-Path $StagedTools 'capture_tiles.py')) -ne $ActualCapSha) {
        throw "STOP [2/6 local staging]: copied capture_tiles.py hash mismatch"
    }
    if ((Get-Sha256Hex -LiteralPath (Join-Path $StagedKoDir 'arducam_64mp.ko')) -ne $TilesKoSha) {
        throw "STOP [2/6 local staging]: copied KO hash mismatch"
    }

    if ($FocusArgs -and -not (Test-Path -LiteralPath (Join-Path $LocalStage 'rzcam\af-tools'))) {
        throw 'STOP [2/6 local staging]: focus options need the VCM KO (retrieved\build-vcm\mod\dw9807-vcm.ko)'
    }

    # Board job, kept in a file so it can outlive the SSH session.
    $JobText = @'
#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# job.sh start: run once detached, then follow | follow: only follow | run: internal
S='@STAGE@'
case "${1:-}" in
run)
    echo $$ > "$S/run/pid"
    (
        set -eu
        LPID=$(cat /tmp/rzcam.lock/pid 2>/dev/null || true)
        if [ -n "$LPID" ] && kill -0 "$LPID" 2>/dev/null; then echo REMOTE_STOP=ANOTHER_CAPTURE_RUNNING; exit 16; fi
        RSHA=$(sha256sum "$S/rzcam/SHA256SUMS" | cut -d ' ' -f1)
        if [ "$RSHA" != '@RZCAM_SHA@' ]; then echo REMOTE_STOP=RZCAM_MANIFEST_MISMATCH; exit 11; fi
        (cd "$S/rzcam" && sha256sum -c SHA256SUMS) || { echo REMOTE_STOP=RZCAM_HASH_FAILED; exit 12; }
        CSHA=$(sha256sum "$S/tiles-tools/capture_tiles.py" | cut -d ' ' -f1)
        if [ "$CSHA" != '@CAP_SHA@' ]; then echo REMOTE_STOP=CAPTURE_TILES_HASH_MISMATCH; exit 13; fi
        KSHA=$(sha256sum "$S/ko-tiles/arducam_64mp.ko" | cut -d ' ' -f1)
        if [ "$KSHA" != '@KO_SHA@' ]; then echo REMOTE_STOP=TILES_KO_HASH_MISMATCH; exit 14; fi
        sh "$S/rzcam/install.sh" || { echo REMOTE_STOP=INSTALL_FAILED; exit 15; }
        mkdir -p /home/root/rzcam/tiles-tools /home/root/rzcam/ko-tiles
        cp "$S/tiles-tools/capture_tiles.py" /home/root/rzcam/tiles-tools/capture_tiles.py
        chmod 0755 /home/root/rzcam/tiles-tools/capture_tiles.py
        cp "$S/ko-tiles/arducam_64mp.ko" /home/root/rzcam/ko-tiles/arducam_64mp.ko
        cp "$S/ko-tiles/arducam_64mp.ko.sha256" /home/root/rzcam/ko-tiles/arducam_64mp.ko.sha256
        chmod 0644 /home/root/rzcam/ko-tiles/arducam_64mp.ko /home/root/rzcam/ko-tiles/arducam_64mp.ko.sha256
        RUN_RC=0
        /home/root/rzcam/rzcam-still --tiles auto @CAPTURE_ARGS@ || RUN_RC=$?
        echo "RZCAM_TILES_REMOTE_RC=$RUN_RC"
    )
    echo $? > "$S/run/rc.tmp"
    mv "$S/run/rc.tmp" "$S/run/rc"
    exit 0 ;;
start)
    # mkdir is atomic: only the first start launches the job.
    if mkdir "$S/run" 2>/dev/null; then
        if command -v setsid >/dev/null 2>&1; then
            setsid sh "$S/job.sh" run </dev/null >"$S/run/log" 2>&1 &
        else
            (trap '' HUP; exec sh "$S/job.sh" run) </dev/null >"$S/run/log" 2>&1 &
        fi
    fi ;;
esac
[ -d "$S/run" ] || { echo REMOTE_STOP=JOB_NOT_STARTED; exit 0; }
N=0
DEAD=0
while :; do
    DONE=0
    [ ! -f "$S/run/rc" ] || DONE=1
    T=$(wc -l 2>/dev/null < "$S/run/log") || T=0
    if [ "$T" -gt "$N" ]; then
        sed -n "$((N + 1)),$((T))p" "$S/run/log" || exit 1
        N=$((T))
    fi
    if [ "$DONE" = 1 ]; then echo "RZCAM_JOB_RC=$(cat "$S/run/rc")"; exit 0; fi
    if kill -0 "$(cat "$S/run/pid" 2>/dev/null)" 2>/dev/null; then DEAD=0; else DEAD=$((DEAD + 1)); fi
    if [ "$DEAD" -ge 5 ]; then echo REMOTE_STOP=JOB_DIED; exit 0; fi
    sleep 2
done
'@
    $JobText = $JobText.Replace("`r`n", "`n").Replace('@STAGE@', $RemoteStage).Replace('@RZCAM_SHA@', $RzcamManifestSha)
    $JobText = $JobText.Replace('@CAP_SHA@', $ActualCapSha).Replace('@KO_SHA@', $TilesKoSha)
    $JobText = $JobText.Replace('@CAPTURE_ARGS@', "--tiles-layout $Layout --exposure $Exposure --gain $Gain --skip $Skip$FocusArgs")
    $JobPath = Join-Path $LocalStage 'job.sh'
    [System.IO.File]::WriteAllText($JobPath, "$JobText`n", [System.Text.UTF8Encoding]::new($false))
    $JobSha = Get-Sha256Hex -LiteralPath $JobPath

    if ($Resume) {
        Write-Host "[3/6] Resume ${Resume}: upload skipped."
    }
    else {
        Write-Host "[3/6] Uploading verified bundle to ${Target}:${RemoteStage} (SSH/SCP call 1/3)..."
        $ScpUp = Invoke-NativeSafe -FilePath 'scp' -Arguments ($SshOpts + @('-r', $LocalStage, "${Target}:${RemoteStage}")) -StreamOutput
        if ($ScpUp.ExitCode -ne 0) {
            Write-Host "[촬영 시작 안 됨] 업로드에 실패했습니다. 연결을 확인하고 같은 명령을 다시 실행하세요."
            throw "STOP [3/6 upload]: scp failed (rc=$($ScpUp.ExitCode))"
        }
    }

    Write-Host "[4/6] Installing strictly under /home/root/rzcam/ and running rzcam-still --tiles auto (SSH/SCP call 2/3, more only if the connection drops)..."
    Write-Host "PC 창이 닫히거나 연결이 끊겨도 보드 촬영은 계속됩니다. 이어받는 명령:"
    Write-Host "RESUME_COMMAND: $ResumeCmd"
    # The job runs detached from SSH; a second 'start' only follows, so a reconnect never captures twice.
    $RemoteCmd = "if [ ! -f '$RemoteStage/job.sh' ]; then echo REMOTE_STOP=JOB_FILES_MISSING; exit 0; fi; "
    if (-not $Resume) {
        $RemoteCmd += "JSHA=`$(sha256sum '$RemoteStage/job.sh' | cut -d ' ' -f1); " +
            "if [ `${JSHA:-empty} != '$JobSha' ]; then echo REMOTE_STOP=JOB_HASH_MISMATCH; exit 0; fi; "
    }
    $JobMode = if ($Resume) { 'follow' } else { 'start' }
    $RemoteCmd += "sh '$RemoteStage/job.sh' $JobMode"

    $Deadline = $null
    while ($true) {
        $SshRes = Invoke-NativeSafe -FilePath 'ssh' -Arguments ($SshOpts + @($Target, $RemoteCmd)) -StreamOutput
        if (@($SshRes.Lines | Where-Object { $_ -match '^(RZCAM_JOB_RC=\d+|REMOTE_STOP=\S+)$' }).Count -gt 0) { break }
        if ($null -eq $Deadline) { $Deadline = (Get-Date).AddMinutes($ReconnectMinutes) }
        if ((Get-Date) -ge $Deadline) {
            Write-Host "CAPTURE_STATUS=UNKNOWN"
            Write-Host "[상태 미확인] 보드에 다시 접속하지 못해 촬영이 끝났는지 모릅니다. 보드 작업은 계속되고 있을 수 있으니 재부팅하지 말고, 연결을 확인한 뒤 아래 한 줄로 이어받으세요."
            Write-Host "RESUME_COMMAND: $ResumeCmd"
            throw "STOP [4/6 connection lost]: ssh_rc=$($SshRes.ExitCode); board job state unknown"
        }
        Write-Host "[4/6] SSH 연결이 끊겼습니다(rc=$($SshRes.ExitCode)). 보드 작업은 SSH와 별도로 실행됩니다. 10초 뒤 다시 접속합니다(기록은 처음부터 다시 표시)."
        Start-Sleep -Seconds 10
    }

    $RemoteStopLine = @($SshRes.Lines | Where-Object { $_ -like 'REMOTE_STOP=*' }) | Select-Object -Last 1
    $DirLine = @($SshRes.Lines | Where-Object { $_ -like 'RZCAM_TILES_DIR=*' }) | Select-Object -Last 1
    $RunRcLine = @($SshRes.Lines | Where-Object { $_ -match '^RZCAM_TILES_REMOTE_RC=\d+$' }) | Select-Object -Last 1
    $ErrLine = @($SshRes.Lines | Where-Object { $_ -like 'rzcam: ERROR:*' }) | Select-Object -Last 1
    $RemoteRunRc = if ($RunRcLine) { [int]($RunRcLine -replace '^RZCAM_TILES_REMOTE_RC=', '') } else { 1 }
    $reason = if ($RemoteStopLine) { $RemoteStopLine } elseif ($ErrLine) { $ErrLine } else { "rc=$RemoteRunRc" }

    if ($RemoteRunRc -ne 0 -or -not $DirLine) {
        Write-Host "CAPTURE_STATUS=INCOMPLETE"
        if ($reason -match 'ANOTHER_CAPTURE_RUNNING|another_rzcam_process') {
            Write-Host "[촬영 미완료] 다른 촬영이 진행 중이라 이번 촬영은 시작하지 않았습니다($reason). 재부팅하지 말고 끝나기를 기다리거나, 그 실행이 표시한 RESUME_COMMAND로 이어받으세요."
        }
        else {
            Write-Host "[촬영 미완료] 보드 작업이 끝까지 완료되지 않았습니다($reason). 이 결과는 사용할 수 없습니다. 원인을 확인하고 보드를 재부팅한 뒤 처음부터 다시 촬영하세요."
        }
        if ($reason -match 'reboot_required') {
            Write-Host "USER_ACTION_REQUIRED: Different arducam_64mp KO is currently loaded. Reboot manually (ssh $Target reboot), then re-run this script."
        }
    }
    else {
        Write-Host "CAPTURE_STATUS=COMPLETE"
    }
    if (-not $DirLine) {
        throw "STOP [4/6 remote run]: $reason"
    }

    $RemoteOutDir = ($DirLine -replace '^RZCAM_TILES_DIR=', '').Trim()
    if ($RemoteOutDir -notmatch '^/tmp/rzcam-tiles\.[A-Za-z0-9]+$') {
        throw "STOP [4/6 remote run]: unexpected RZCAM_TILES_DIR format: $RemoteOutDir"
    }
    $LocalOutDir = Join-Path $OutBase (($RemoteOutDir -split '/')[-1])

    Write-Host "[5/6] Retrieving ${RemoteOutDir} to PC and verifying local SHA256SUMS (SSH/SCP call 3/3)..."
    New-Item -ItemType Directory -Force -Path $OutBase | Out-Null
    try {
        $ScpDown = Invoke-NativeSafe -FilePath 'scp' -Arguments ($SshOpts + @('-r', "${Target}:${RemoteOutDir}", $OutBase)) -StreamOutput
        if ($ScpDown.ExitCode -ne 0) {
            throw "STOP [5/6 retrieve]: scp failed (rc=$($ScpDown.ExitCode)). Board evidence remains at $RemoteOutDir until reboot."
        }
        if ($RemoteRunRc -eq 0) {
            Verify-LocalSha256Sums -DirPath $LocalOutDir -Label 'rzcam-tiles'
        }
    }
    catch {
        if ($RemoteRunRc -eq 0) {
            Write-Host "RETRIEVE_STATUS=FAILED"
            Write-Host "[회수만 실패] 촬영은 보드에서 정상 완료됐고 PC로 가져오기만 실패했습니다. PC 폴더($LocalOutDir)는 아직 미완성입니다. 재부팅하면 원본이 사라지므로 재부팅하지 말고 아래 한 줄로 이어서 회수하세요."
            Write-Host "RESUME_COMMAND: $ResumeCmd"
        }
        throw
    }

    if ($RemoteRunRc -ne 0) {
        Write-Host "LOCAL_RZCAM_TILES_DIR=$LocalOutDir"
        Write-Host "USER_ACTION_REQUIRED: Reboot board manually (ssh $Target reboot) before returning to baseline rzcam."
        throw "STOP [6/6 board capture failed]: rc=$RemoteRunRc ($reason); inspect $LocalOutDir"
    }

    Write-Host "[6/6] Running PC registration verification (verify_tiles.py) and 9152x6944 stitching (stitch_4x2.py)..."
    $ManifestPath = Join-Path $LocalOutDir 'manifest.json'
    $RegReportPath = Join-Path $LocalOutDir 'registration-report.json'
    $ValManifestPath = Join-Path $LocalOutDir 'manifest.validated.json'

    $VerRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
        $VerifyScript, $ManifestPath,
        '--calib-report', $CalibReport,
        '--report', $RegReportPath
    ) -StreamOutput
    $VerRc = $VerRes.ExitCode
    if (-not (Test-Path -LiteralPath $RegReportPath)) {
        Write-Host "LOCAL_RZCAM_TILES_DIR=$LocalOutDir"
        Write-Host "USER_ACTION_REQUIRED: Reboot board manually (ssh $Target reboot) before returning to baseline rzcam."
        throw "STOP [6/6 verify_tiles.py]: registration-report.json not written (rc=$VerRc)"
    }

    $regObj = Get-Content -LiteralPath $RegReportPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $regVerdict = [string]$regObj.overall_verdict
    $stitchManifest = $ManifestPath

    if ($VerRc -eq 0 -and $regVerdict -eq 'PASS_ALL_SEAMS_EXACT_1TO1') {
        $PromRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
            $VerifyScript, $ManifestPath,
            '--calib-report', $CalibReport,
            '--report', $RegReportPath,
            '--write-validated-manifest', $ValManifestPath
        )
        if ($PromRes.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $ValManifestPath)) {
            $PromRes.Lines | ForEach-Object { Write-Host "  $_" }
            throw "STOP [6/6 promote manifest]: failed to write manifest.validated.json"
        }
        $stitchManifest = $ValManifestPath
    }

    $StitchRes = Invoke-NativeSafe -FilePath 'python' -Arguments @(
        $StitchScript, $stitchManifest,
        '--registration-report', $RegReportPath,
        '--calib-report', $CalibReport,
        '--out-dir', $LocalOutDir
    ) -StreamOutput
    $StitchRc = $StitchRes.ExitCode

    $SummaryTxtPath = Join-Path $LocalOutDir 'stitch-summary.txt'
    $SummaryJsonPath = Join-Path $LocalOutDir 'stitch-summary.json'
    if (Test-Path -LiteralPath $SummaryTxtPath) {
        Write-Host ""
        Write-Host "=== rzcam --tiles auto 9152x6944 stitch summary ==="
        Get-Content -LiteralPath $SummaryTxtPath -Encoding UTF8 | ForEach-Object { Write-Host "  $_" }
    }

    $stitchStatus = 'UNKNOWN'
    if (Test-Path -LiteralPath $SummaryJsonPath) {
        $stObj = Get-Content -LiteralPath $SummaryJsonPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $stitchStatus = [string]$stObj.stitch_status
    }

    Write-Host ""
    Write-Host "LOCAL_RZCAM_TILES_DIR=$LocalOutDir"
    Write-Host "REGISTRATION_VERDICT=$regVerdict"
    Write-Host "STITCH_STATUS=$stitchStatus"
    Write-Host "USER_ACTION_REQUIRED: Reboot board manually (ssh $Target reboot) before returning to baseline rzcam capture."

    if ($stitchStatus -eq 'ABORTED_REGISTRATION_FAIL') {
        throw "STOP [6/6 registration failed]: verdict=$regVerdict stitch_status=$stitchStatus (rc=$StitchRc); inspect $SummaryTxtPath"
    }
    if ($StitchRc -ne 0) {
        throw "STOP [6/6 stitch/save error, not a registration result]: verdict=$regVerdict stitch_status=$stitchStatus (rc=$StitchRc); no stitched image was kept. The capture in $LocalOutDir is complete, do not capture again: fix the error printed above (for example free disk space) and run tools\reverify-tiles-4x2.ps1 -CaptureDir on it"
    }
}
finally {
    if (Test-Path -LiteralPath $LocalStage) {
        Remove-Item -Recurse -Force -LiteralPath $LocalStage -ErrorAction SilentlyContinue
    }
}
