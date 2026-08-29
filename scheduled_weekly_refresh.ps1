#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Scheduled Friday wrapper around weekly_data_refresh.ps1 + rebuild_scan_matrices.ps1
  that adds (1) an Alpaca-API-down check with hourly retry and (2) a STUDY GUARD
  that DEFERS the whole run while a notebook-10 study / Top-N finalist sweep is
  active.

.DESCRIPTION
  This is the ONLY thing that should touch the lake or the scan-matrix store on a
  schedule, so it never collides with a multi-day study. Do NOT also register the
  standalone weekly_data_refresh.ps1 / rebuild_scan_matrices.ps1 tasks.

  WHY the guard covers the REFRESH too (not just the rebuild): a running study
  reads the lake DIRECTLY per fold and reads the matrix store; the whole-lake
  dataset_hash drifts on ANY lake change, and daily bars are retroactively
  split-adjusted -- so refreshing the lake mid-study can silently corrupt it, not
  merely leave matrices stale. Therefore if a study/sweep is active we defer the
  ENTIRE run; next week's -LookbackDays 15 re-covers the skipped week.

  Docker lifecycle:
    Before STEP 0, the wrapper snapshots whether Docker Desktop and each Quants
    Lab Compose service were running.  It starts Docker Desktop and the stack as
    needed.  If no study is launched, a finally block restores that exact state.
    If STEP 6 launches the detached study, cleanup is handed off through a
    durable lifecycle state file and occurs after the 20-60h study finishes.

  Flow:
    STEP 0  Alpaca health check (scripts/alpaca_health_check.py, SIP feed). DOWN ->
            wait 1h and retry up to -AlpacaMaxRetries; AUTH/config error -> abort.
    STEP 1  Study guard (scripts/check_study_active.py). Proceeds ONLY on a clean
            rc==1 + '-> IDLE'; ANY other result (ACTIVE, or a docker/script/OOM
            failure) DEFERS the whole run (fail-safe).
    STEP 2  Lake refresh: weekly_data_refresh.ps1 -LookbackDays N -Rpm R. ONE pass now
            refreshes ALL lake datasets -- bars/quotes/trades/fine PLUS halts, official
            auctions, and corporate actions (-HaltsStart / -CorpActionsStart set the
            halt/CA full-history re-fetch window; every dataset is on by default).
    STEP 3  Re-check the guard (a study may have started during the refresh). Not
            idle -> SKIP the rebuild + write MATRICES_STALE.flag + warn.
    STEP 4  rebuild_scan_matrices.ps1 -- rebuilds the fast_realism matrices
            (validation + holdout) from the refreshed lake. The FR config anchors its
            window to the LATEST lake session (backtest.{start,end}_date: auto), so each
            weekly rebuild re-targets the freshest data -> tuned params track the latest
            data, and notebook 10 (same config + lake) reuses this matrix with no
            launch-time rebuild. Clears the stale flag. (Set explicit dates in the config
            to freeze the window; IR is retired -- pass -Configs to rebuild it.)
    STEP 5  Notebook-10 READINESS check (scripts/check_nb10_ready.py in the lab):
            proves the study would clear every launch gate NOW -- contract parity
            (catches a re-mirrored contract with an un-reconciled hand-tuned study
            config, the 2026-07-07 OptunaParityError), stale-flag, matrix freshness
            over the auto-anchored fold-val sessions, Optuna storage. FAIL -> writes
            NB10_NOT_READY.flag with the reasons (cleared on the next passing check);
            the lake/matrices are still fine -- this is an early warning, not a rollback.
    STEP 6  Launch the weekly notebook-10 study: fires the ON-DEMAND scheduled task
            'bowaka_v2 weekly study run' (run_weekly_study.ps1 -- stops xmrig, runs
            papermill 10_optuna_walkforward.ipynb with notebook defaults to a dated
            notebooks/runs/ copy, restarts xmrig when done). A separate task because
            THIS task's ExecutionTimeLimit would kill the 20-60h study if it ran
            as a child process (both tasks now carry a 100h limit -- the 2026-07-10
            run was killed at the old 8h limit mid-refresh, a ~9h week). Only fired
            when STEP 5 reported READY; skipped (with a loud log line) otherwise.

.NOTES
  REGISTRATION (mandatory shape -- Docker Desktop is per-user, so the task MUST
  run as the interactive user; SYSTEM or 'run whether logged on or not' cannot
  launch/use the user's Docker Desktop engine). Docker Desktop itself and the
  Quants Lab stack may be off when the task fires: this script starts them and
  later restores their original state. Register with Register-ScheduledTask as
  user 'trevo', logged-on (Interactive) -- see the footer for the exact command.

  Live trading on the host is unaffected (this only touches the quants-lab lake +
  matrix store in the ql-jupyter container).

  -DryRun runs the Alpaca + guard checks and logs the decision WITHOUT refreshing
  or rebuilding -- use it to validate the guard while a study is running.
#>
[CmdletBinding()]
param(
    [int]    $LookbackDays     = 15,
    [int]    $Rpm              = 9000,
    [int]    $AlpacaMaxRetries = 6,      # hourly retries for Alpaca downtime (6h)
    [int]    $RetryIntervalSec = 3600,
    [string] $HaltsStart       = "2023-09-01",   # full-history halt re-fetch window start (-> weekly_data_refresh.ps1)
    [string] $CorpActionsStart = "2023-09-01",   # full-history corp-actions re-fetch window start (2026-06-23: pushed 2025-08-01 -> 2023-09-01 to match the deeper minute/daily backfill floor; CA drives survivorship over the new fold windows)
    [string] $Container        = "ql-jupyter",
    [int]    $DockerDesktopStartTimeoutSec = 300,
    [int]    $DockerDesktopStopTimeoutSec  = 180,
    [int]    $ComposeStartTimeoutSec       = 600,
    [int]    $LifecycleHandoffTimeoutSec   = 120,
    [switch] $DryRun
)

$ErrorActionPreference = "Stop"

# PowerShell 7+ REQUIRED (the scheduled task uses pwsh). Under Windows PowerShell 5.1 the STEP 4
# rebuild's `docker exec ... bash -lc <heredoc>` is mangled by 5.1's native-argument quoting and
# SILENTLY NO-OPS while returning success (2026-07-18 incident: a hand-run under powershell.exe
# refreshed the lake fine but the "rebuild" built nothing, then falsely cleared MATRICES_STALE.flag;
# only the STEP 5 readiness gate stopped a degraded study from launching). Abort BEFORE the ~9h
# refresh so a hand-run can't half-complete.
if ($PSVersionTable.PSVersion.Major -lt 7) {
    Write-Error "scheduled_weekly_refresh.ps1 requires PowerShell 7+ (pwsh). Under Windows PowerShell $($PSVersionTable.PSVersion) the in-container scan-matrix rebuild silently no-ops. Re-run with:  pwsh -NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit 1
}

$Python    = "/opt/conda/envs/quants-lab/bin/python"
$repo      = $PSScriptRoot
$ts        = Get-Date -Format "yyyyMMdd_HHmmss"
$hostLog   = Join-Path $repo "scheduled_weekly_refresh_$ts.log"
$staleFlag = Join-Path $repo "MATRICES_STALE.flag"
$readyFlag = Join-Path $repo "NB10_NOT_READY.flag"
$composeFile = Join-Path $repo "quantslab_desktop_compose.yaml"
$lifecycleScript = Join-Path $repo "scripts\windows_docker_lifecycle.ps1"
$lifecycleStatePath = Join-Path $repo "WEEKLY_DOCKER_LIFECYCLE.json"
$studyTask = "bowaka_v2 weekly study run"
$dockerCleanupHandedOff = $false
$dockerCleanupSuppressed = $false

function Log([string]$m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
    Write-Host $line
    Add-Content -LiteralPath $hostLog -Value $line
}

if (-not (Test-Path -LiteralPath $lifecycleScript)) {
    Log "FATAL: Docker lifecycle helper is missing: $lifecycleScript"
    exit 1
}
. $lifecycleScript
$dockerLogger = { param([string]$message) Log $message }

# Run the study guard. Returns Idle=$true ONLY on a clean rc==1 + '-> IDLE'
# sentinel; every other outcome (ACTIVE rc==0, docker/script/OOM failure -> any
# other code, garbled output) is treated as NOT idle so the run is deferred.
function Test-StudyIdle {
    $out = (docker exec $Container bash -lc "cd /quants-lab && $Python scripts/check_study_active.py" 2>&1 | Out-String).Trim()
    $rc  = $LASTEXITCODE
    $idle = (($rc -eq 1) -and ($out -match '-> IDLE'))
    return [PSCustomObject]@{ Idle = $idle; Rc = $rc; Out = $out }
}

Log "=== scheduled_weekly_refresh start (DryRun=$DryRun LookbackDays=$LookbackDays Rpm=$Rpm HaltsStart=$HaltsStart CorpActionsStart=$CorpActionsStart) ==="

try {
    # A prior hard kill can leave a lifecycle transaction behind.  Never tear
    # down an environment still owned by a running detached study; otherwise,
    # restore the abandoned transaction before capturing a new baseline.
    $existingLifecycle = Read-WeeklyDockerLifecycleState -StatePath $lifecycleStatePath
    if ($null -ne $existingLifecycle) {
        $studyTaskState = (Get-ScheduledTask -TaskName $studyTask -ErrorAction SilentlyContinue).State
        $ownerStillRunning = $false
        if ($existingLifecycle.owner_pid -and ([int]$existingLifecycle.owner_pid -ne $PID)) {
            $ownerStillRunning = $null -ne (Get-Process -Id ([int]$existingLifecycle.owner_pid) -ErrorAction SilentlyContinue)
        }
        if (($existingLifecycle.cleanup_owner -eq "study") -and
            (($studyTaskState -eq "Running") -or $ownerStillRunning)) {
            Log "Existing lifecycle run $($existingLifecycle.run_id) is owned by the running weekly study -- deferring this refresh without touching Docker."
            exit 0
        }

        if ($ownerStillRunning) {
            $dockerCleanupSuppressed = $true
            Log "FATAL: lifecycle run $($existingLifecycle.run_id) is still owned by process $($existingLifecycle.owner_pid); refusing a concurrent Docker mutation."
            exit 1
        }

        Log "Recovering abandoned Docker lifecycle run $($existingLifecycle.run_id) (phase=$($existingLifecycle.phase), owner=$($existingLifecycle.cleanup_owner))."
        Restore-WeeklyDockerLifecycle `
            -StatePath $lifecycleStatePath `
            -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
            -DesktopStopTimeoutSeconds $DockerDesktopStopTimeoutSec `
            -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
            -Logger $dockerLogger
    }

    $null = Initialize-WeeklyDockerLifecycle `
        -RepoRoot $repo `
        -ComposeFile $composeFile `
        -StatePath $lifecycleStatePath `
        -CleanupOwner "wrapper" `
        -JupyterContainer $Container `
        -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
        -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
        -Logger $dockerLogger

    # Escalate if a prior run left matrices stale (visible, not silent).
    if (Test-Path -LiteralPath $staleFlag) {
        $age = [int]((Get-Date) - (Get-Item -LiteralPath $staleFlag).LastWriteTime).TotalHours
        Log "WARNING: MATRICES_STALE.flag present (${age}h old) -- a prior run refreshed the lake but did NOT rebuild matrices. They are stale until a rebuild succeeds."
    }
    if (Test-Path -LiteralPath $readyFlag) {
        $age = [int]((Get-Date) - (Get-Item -LiteralPath $readyFlag).LastWriteTime).TotalHours
        Log "WARNING: NB10_NOT_READY.flag present (${age}h old) -- the last readiness check found a launch gate that would refuse notebook 10 (see the flag file). This run re-checks at STEP 5."
    }

# --- STEP 0: Alpaca health check + hourly retry ----------------------------
$alpacaCmd = "cd /quants-lab && PYTHONPATH=research_notebooks/bowaka_common/src $Python scripts/alpaca_health_check.py"
$alpacaUp  = $false
for ($i = 1; $i -le $AlpacaMaxRetries; $i++) {
    $out = (docker exec $Container bash -lc $alpacaCmd 2>&1 | Out-String).Trim()
    $rc  = $LASTEXITCODE
    Log "Alpaca check (attempt $i/$AlpacaMaxRetries): rc=$rc | $out"
    if ($rc -eq 0) { $alpacaUp = $true; break }
    if ($rc -eq 2) { Log "FATAL: Alpaca credential/entitlement error (not transient) -- aborting."; exit 2 }
    if ($DryRun)   { Log "(DryRun) Alpaca DOWN -- would sleep 1h and retry; not sleeping in DryRun."; break }
    if ($i -lt $AlpacaMaxRetries) {
        Log "Alpaca DOWN -- sleeping $([int]($RetryIntervalSec/60))min, then retry..."
        Start-Sleep -Seconds $RetryIntervalSec
    }
}
if (-not $alpacaUp) {
    if ($DryRun) { Log "(DryRun) Alpaca not confirmed up -- would abort; next week's -LookbackDays $LookbackDays re-covers." }
    else { Log "Alpaca still down after $AlpacaMaxRetries hourly attempts -- aborting. Next week's -LookbackDays $LookbackDays re-covers."; exit 1 }
}

# --- STEP 1: study guard (defer the ENTIRE run if a study/sweep is active) ---
$g = Test-StudyIdle
Log "Study guard: rc=$($g.Rc) | $($g.Out)"

if ($DryRun) {
    Log "(DryRun) Decision: $(if ($g.Idle) {'IDLE -> would refresh the lake + rebuild matrices.'} else {'NOT idle -> would DEFER the entire run (no refresh, no rebuild).'})"
    Log "(DryRun) No refresh/rebuild performed."
    Log "=== scheduled_weekly_refresh end (DryRun) ==="
    exit 0
}

if (-not $g.Idle) {
    Log "STUDY/SWEEP ACTIVE (or guard inconclusive rc=$($g.Rc)) -- DEFERRING the entire run."
    Log "  Refreshing the lake mid-study can corrupt it (per-fold lake reads + whole-lake dataset_hash drift), so nothing was touched."
    Log "  Next week's -LookbackDays $LookbackDays re-covers this week. To run now, wait until no study is active and run this script by hand."
    Log "=== scheduled_weekly_refresh end (deferred) ==="
    exit 0
}

# --- STEP 2: lake refresh --------------------------------------------------
# 2026-07-01 incident fix: PRE-SET the stale flag before the lake is touched and
# clear it only after a successful matrix rebuild (STEP 4). On 2026-06-26 the
# wrapper was killed mid-refresh (native stderr + EAP='Stop' NativeCommandError)
# so the failure branches below never ran: the lake mutated, no flag was written,
# and the next study silently ran ~15x degraded against the stale matrix. With
# the flag pre-set, ANY death mode (exception, reboot, logoff) leaves the
# breadcrumb, and the study-side freshness gate refuses to start.
Set-Content -LiteralPath $staleFlag -Value "Lake refresh STARTED $ts and has not completed a matrix rebuild yet (in progress, or the wrapper died mid-run). Run rebuild_scan_matrices.ps1 (or rerun scheduled_weekly_refresh.ps1) before starting a study."
Log "Pre-set stale-marker $staleFlag (cleared only after a successful matrix rebuild)."
Log "IDLE + Alpaca UP -- running lake refresh (ALL datasets: bars/quotes/trades/fine + halts/auctions/corp-actions; weekly_data_refresh.ps1 -LookbackDays $LookbackDays -Rpm $Rpm -HaltsStart $HaltsStart -CorpActionsStart $CorpActionsStart)..."
try {
    & (Join-Path $repo "weekly_data_refresh.ps1") -LookbackDays $LookbackDays -Rpm $Rpm -HaltsStart $HaltsStart -CorpActionsStart $CorpActionsStart
} catch {
    Set-Content -LiteralPath $staleFlag -Value "Lake refresh CRASHED $ts ($($_.Exception.Message)); the lake may be partially written + dataset_hash drifted. Rerun the refresh + rebuild_scan_matrices.ps1 before starting a study."
    Log "FATAL: lake refresh threw: $($_.Exception.Message) -- stale-marker kept. Skipping rebuild."
    exit 1
}
if ($LASTEXITCODE -ne 0) {
    $rc = $LASTEXITCODE
    Set-Content -LiteralPath $staleFlag -Value "Lake refresh FAILED $ts (exit $rc); the lake may be partially written + dataset_hash drifted. Rerun the refresh + rebuild_scan_matrices.ps1 before starting a study."
    Log "FATAL: lake refresh failed (exit $rc) -- wrote $staleFlag (lake may be partial). Skipping rebuild."
    exit $rc
}
Log "Lake refresh complete."

# --- STEP 3: re-check guard (a study may have started during the refresh) ---
$g2 = Test-StudyIdle
Log "Study guard (pre-rebuild re-check): rc=$($g2.Rc) | $($g2.Out)"
if (-not $g2.Idle) {
    Log "A study/sweep started during the refresh -- SKIPPING the rebuild (a rebuild would clobber the store it reads)."
    Set-Content -LiteralPath $staleFlag -Value "Lake refreshed $ts but matrices NOT rebuilt (a study/sweep started during the refresh). Run rebuild_scan_matrices.ps1 once idle. NB: that just-started study is reading the refreshed lake -- restart it after rebuilding."
    Log "WARNING: lake refreshed but matrices NOT rebuilt -> STALE. Wrote $staleFlag. Rebuild with .\rebuild_scan_matrices.ps1 once idle."
    Log "=== scheduled_weekly_refresh end (rebuild skipped, stale) ==="
    exit 0
}

# --- STEP 4: rebuild scan matrices (validation + holdout) ------------------
Log "Still idle -- rebuilding scan matrices (validation + holdout)..."
try {
    & (Join-Path $repo "rebuild_scan_matrices.ps1")
    $rc = $LASTEXITCODE
} catch {
    Set-Content -LiteralPath $staleFlag -Value "Lake refreshed $ts but matrix rebuild CRASHED ($($_.Exception.Message)). Rerun rebuild_scan_matrices.ps1 before starting a study."
    Log "matrix rebuild threw: $($_.Exception.Message) -- stale-marker kept."
    exit 1
}
if ($rc -ne 0) {
    Set-Content -LiteralPath $staleFlag -Value "Lake refreshed $ts but matrix rebuild FAILED (exit $rc). Rerun rebuild_scan_matrices.ps1 before starting a study."
    Log "matrix rebuild FAILED (exit $rc) -- wrote $staleFlag. Rerun rebuild_scan_matrices.ps1."
    exit $rc
}
if (Test-Path -LiteralPath $staleFlag) { Remove-Item -LiteralPath $staleFlag -Force; Log "Cleared stale-marker (matrices rebuilt)." }

# --- STEP 5: notebook-10 readiness check ------------------------------------
# Proves nb10 would clear every launch gate NOW (contract parity, stale flag,
# matrix freshness over the auto-anchored fold-val window, Optuna storage) so a
# blocker surfaces Friday night in this log -- not at study launch days later.
Log "STEP 5: notebook-10 readiness check (scripts/check_nb10_ready.py)..."
$readyCmd = "cd /quants-lab/research_notebooks/bowaka_v2_lab && " +
            "PYTHONPATH=src:../bowaka_common/src MARKET_DATA_ROOT=/opt/market_data_cache " +
            "$Python scripts/check_nb10_ready.py"
$prevEAP2 = $ErrorActionPreference
$ErrorActionPreference = "Continue"   # native stderr must not kill the wrapper (2026-07-01 incident class)
$readyOut = (docker exec $Container bash -lc $readyCmd 2>&1 | Out-String).Trim()
$readyRc  = $LASTEXITCODE
$ErrorActionPreference = $prevEAP2
$readyOut -split "`n" | ForEach-Object { Log ("  " + $_.Trim()) }
if ($readyRc -eq 0) {
    if (Test-Path -LiteralPath $readyFlag) { Remove-Item -LiteralPath $readyFlag -Force; Log "Cleared NB10_NOT_READY.flag." }
    Log "notebook 10 is READY to launch."
} else {
    Set-Content -LiteralPath $readyFlag -Value "check_nb10_ready FAILED $ts (rc=$readyRc). Lake + matrices refreshed OK, but a launch gate would refuse notebook 10:`n$readyOut"
    Log "WARNING: notebook 10 NOT READY (rc=$readyRc) -- wrote $readyFlag. The lake/matrices are fine; fix the gate failure above (e.g. reconcile the study config to a re-mirrored contract) before launching."
}

# --- STEP 6: launch the weekly notebook-10 study (detached aux task) ---------
# Fired ONLY when STEP 5 reported READY. The aux task (run_weekly_study.ps1)
# stops xmrig, papermills nb10 to a dated notebooks/runs/ copy (open it in
# Jupyter mid-run -- papermill saves after every cell), and restarts xmrig when
# the run ends. It must be its own scheduled task: this wrapper's
# ExecutionTimeLimit kills its whole process tree at expiry, and the study
# needs 20-60h (both tasks now carry a 100h limit).
if ($readyRc -eq 0) {
    if (Get-ScheduledTask -TaskName $studyTask -ErrorAction SilentlyContinue) {
        try {
            $handoffState = Set-WeeklyDockerLifecycleHandoffPending `
                -StatePath $lifecycleStatePath `
                -Logger $dockerLogger
            Start-ScheduledTask -TaskName $studyTask
            Log "STEP 6: start requested for '$studyTask'; waiting up to ${LifecycleHandoffTimeoutSec}s for explicit Docker-cleanup ownership claim."
            if (Wait-WeeklyDockerLifecycleClaim `
                    -StatePath $lifecycleStatePath `
                    -RunId $handoffState.run_id `
                    -TimeoutSeconds $LifecycleHandoffTimeoutSec) {
                $dockerCleanupHandedOff = $true
                Log "STEP 6: detached study claimed Docker cleanup ownership (log: run_weekly_study_<ts>.log; executed notebook lands in research_notebooks/bowaka_v2_lab/notebooks/runs/)."
            } else {
                $lateState = Read-WeeklyDockerLifecycleState -StatePath $lifecycleStatePath
                if (($null -ne $lateState) -and ($lateState.cleanup_owner -eq "study")) {
                    # The claim landed at the timeout boundary.  Ownership in
                    # the durable state file wins; never stop its workload.
                    $dockerCleanupHandedOff = $true
                    Log "STEP 6: detached study claim arrived at the handoff timeout boundary; study retains Docker cleanup ownership."
                } else {
                    # Prevent a genuinely late task from claiming the
                    # environment after restoration has begun.
                    $task = Get-ScheduledTask -TaskName $studyTask -ErrorAction SilentlyContinue
                    if ($task.State -eq "Running") {
                        Stop-ScheduledTask -TaskName $studyTask -ErrorAction SilentlyContinue
                    }
                    Log "WARNING: '$studyTask' did not claim Docker cleanup within ${LifecycleHandoffTimeoutSec}s; stopped any unclaimed task instance. Wrapper retains cleanup ownership."
                }
            }
        } catch {
            Log "WARNING: could not start/hand off to '$studyTask': $($_.Exception.Message). Wrapper retains Docker cleanup ownership."
        }
    } else {
        Log "WARNING: scheduled task '$studyTask' is NOT registered -- weekly study NOT launched. Register it (see the footer of run_weekly_study.ps1)."
    }
} else {
    Log "STEP 6: SKIPPED (notebook 10 not ready) -- no study launched, xmrig untouched."
}

Log "=== scheduled_weekly_refresh DONE -- lake refreshed + matrices rebuilt ==="
exit 0
} finally {
    if (-not $dockerCleanupHandedOff -and -not $dockerCleanupSuppressed -and (Test-Path -LiteralPath $lifecycleStatePath)) {
        $finalState = Read-WeeklyDockerLifecycleState -StatePath $lifecycleStatePath
        if (($null -ne $finalState) -and ($finalState.cleanup_owner -eq "study")) {
            Log "Docker cleanup is owned by the detached study; wrapper will not restore it."
        } else {
            try {
                Restore-WeeklyDockerLifecycle `
                    -StatePath $lifecycleStatePath `
                    -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
                    -DesktopStopTimeoutSeconds $DockerDesktopStopTimeoutSec `
                    -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
                    -Logger $dockerLogger
            } catch {
                Log "FATAL: Docker lifecycle restoration failed: $($_.Exception.Message). State retained at $lifecycleStatePath for recovery on the next run."
                throw
            }
        }
    }
}

# ---------------------------------------------------------------------------
# REGISTER the weekly task (Friday 18:30 Mountain Time). MUST run as the
# interactive user 'trevo' -- do NOT use SYSTEM or 'run whether user is logged
# on or not' (that session cannot launch/use the user's Docker Desktop engine).
# Docker Desktop may be off at trigger time; the script starts and restores it.
# Register via the ScheduledTasks module (avoids
# schtasks /TR quoting issues + pins the pwsh path + sets a 100h time limit --
# the old 8h limit KILLED the 2026-07-10 run mid-refresh, a ~9h week, before
# the matrix rebuild / readiness / study-launch steps could run):
#
#   $pwsh = (Get-Command pwsh).Source
#   $act  = New-ScheduledTaskAction -Execute $pwsh -Argument '-NoProfile -ExecutionPolicy Bypass -File "E:\tradingsoftware\quants-lab\scheduled_weekly_refresh.ps1"'
#   $trg  = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Friday -At 6:30pm
#   $prn  = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
#   $set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 100) -StartWhenAvailable -WakeToRun -DontStopOnIdleEnd
#   Register-ScheduledTask -TaskName "bowaka_v2 weekly data refresh" -Action $act -Trigger $trg -Principal $prn -Settings $set -Force
# ---------------------------------------------------------------------------
