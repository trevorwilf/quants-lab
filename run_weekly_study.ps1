#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Launch the weekly notebook-10 walk-forward study (papermill, in-container) with
  xmrig arbitration: stop the miner for the study, restart it when the run ends.

.DESCRIPTION
  October 23-25, 2026: run the paired 30-vs-28 dimension experiment instead of
  the single notebook. Each arm gets 5000 trials, 500 startup trials, 128 finalists,
  and separate study/output identities. See scripts/run_dimension_pruning_experiment.py
  under bowaka_v2_lab. The standard workflow resumes after this date window.

  Started by scheduled_weekly_refresh.ps1 STEP 6 via the ON-DEMAND scheduled task
  'bowaka_v2 weekly study run'. It MUST run as its own scheduled task, not as a
  child of the weekly wrapper: Task Scheduler kills the whole process tree of a
  task at its ExecutionTimeLimit, which would murder this 20-60h study mid-run
  and leave xmrig stopped. The aux task carries a 100h limit
  and RunLevel Highest (xmrig typically runs elevated for MSR/huge-pages access;
  a non-elevated task could not stop it). Safe to fire by hand any time:
      Start-ScheduledTask -TaskName "bowaka_v2 weekly study run"

  Flow:
    PREP    Claim Docker cleanup ownership from the weekly wrapper, or—when
            launched manually—capture/start Docker Desktop and the Compose stack.
            A final outer cleanup restores the exact pre-run state.
    STEP 0  container up + STUDY GUARD (abort if a study/sweep is already active —
            never start a second study on the same store)
    STEP 1  notebook-10 READINESS gate (scripts/check_nb10_ready.py: contract
            parity, stale flag, matrix freshness over the fold-val window,
            Optuna storage). NOT READY -> abort; nothing killed, nothing run.
    STEP 2  xmrig: if running, STOP it (and remember that it was running).
            A kill failure ABORTS (a study racing a miner ~doubles runtime).
    STEP 3  papermill 10_optuna_walkforward.ipynb — NOTEBOOK DEFAULTS (5000
            trials + Top-N finalist sweep) -> dated output notebook
            research_notebooks/bowaka_v2_lab/notebooks/runs/10_optuna_walkforward_<ts>.ipynb
            papermill saves the output notebook AFTER EVERY CELL and autosaves
            a long-running cell's partial output every ~30s
            (--autosave-cell-every 30), so you can open the dated copy in
            Jupyter MID-RUN and watch results appear (Reload Notebook from
            Disk to refresh; treat it read-only). --log-output additionally
            streams cell prints into run_weekly_study_<ts>.log for tailing.
            All normal artifacts (reports, deployable YAMLs, the Postgres
            study) are produced exactly as in a manual run.
    STEP 4  FINALLY: restart xmrig from $XmrigDir — only if STEP 2 stopped it —
            on success AND on failure; then restore the original Compose and
            Docker Desktop state. A papermill failure additionally writes
            WEEKLY_STUDY_FAILED.flag with the log pointer (the weekly wrapper
            escalates a present flag at its next run).

  -DryRun runs STEPs 0-1 and xmrig DETECTION, logging every decision, without
  stopping xmrig or launching papermill.
#>
param(
    [string] $Container = "ql-jupyter",
    [string] $XmrigDir  = "E:\xmrig-6.25.0",
    [string] $XmrigExe  = "xmrig_6.26.0_Custome.exe",
    [int] $DockerDesktopStartTimeoutSec = 300,
    [int] $DockerDesktopStopTimeoutSec  = 180,
    [int] $ComposeStartTimeoutSec       = 600,
    [switch] $DryRun
)
$ErrorActionPreference = "Stop"
$Python   = "/opt/conda/envs/quants-lab/bin/python"
$repo     = $PSScriptRoot
$ts       = Get-Date -Format "yyyyMMdd_HHmmss"
$hostLog  = Join-Path $repo "run_weekly_study_$ts.log"
$failFlag = Join-Path $repo "WEEKLY_STUDY_FAILED.flag"
$labDir   = "/quants-lab/research_notebooks/bowaka_v2_lab"
$nbIn     = "$labDir/notebooks/10_optuna_walkforward.ipynb"
$nbOutRel = "research_notebooks/bowaka_v2_lab/notebooks/runs/10_optuna_walkforward_$ts.ipynb"
$nbOut    = "/quants-lab/$nbOutRel"
# One-weekend experiment. Later weekends retain the normal notebook workflow.
$pruningWeekend = (Get-Date).Date -ge [datetime]'2026-10-23' -and (Get-Date).Date -lt [datetime]'2026-10-26'
$workloadCommand = "/opt/conda/envs/quants-lab/bin/papermill `"$nbIn`" `"$nbOut`" -k python3 --cwd `"$labDir`" --log-output --autosave-cell-every 30"
if ($pruningWeekend) {
    $nbOutRel = "research_notebooks/bowaka_v2_lab/artifacts/dimension_pruning/$ts"
    $workloadCommand = "/opt/conda/envs/quants-lab/bin/python scripts/run_dimension_pruning_experiment.py --run-id $ts"
}
$composeFile = Join-Path $repo "quantslab_desktop_compose.yaml"
$lifecycleScript = Join-Path $repo "scripts\windows_docker_lifecycle.ps1"
$lifecycleStatePath = Join-Path $repo "WEEKLY_DOCKER_LIFECYCLE.json"
$dockerCleanupSuppressed = $false

function Log([string]$m) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m
    Write-Host $line
    Add-Content -LiteralPath $hostLog -Value $line
}

# Project Health reporting is deliberately producer-side. It writes only to a
# local outbox; a separate bounded forwarder handles network delivery. A
# reporting failure never changes this study's exit code or lifecycle cleanup.
$phdPublisher = "E:\ai_agents\project-health-dashboard\producer-kit\integrations\windows\Publish-ProjectHealthTaskEvent.ps1"
$phdOutbox = "E:\ai_agents\project-health-dashboard\runtime\producer\outbox"
$phdStartedAt = [DateTimeOffset]::UtcNow
$phdRunId = "bowaka-study-$($phdStartedAt.ToString('yyyyMMddTHHmmssZ'))-$([Guid]::NewGuid().ToString('N').Substring(0, 12))"
$phdOutcome = "failure"
$phdSummary = "Bowaka weekly long study ended without a verified terminal result."
$phdProgressJob = $null
$phdCleanupException = $null

function Publish-ProjectHealthSafely([hashtable]$Event) {
    try {
        & $phdPublisher @Event | Out-Null
    } catch {
        Write-Warning "Project Health reporting failed; the Bowaka study is unchanged: $($_.Exception.Message)"
    }
}

function Complete-ProjectHealthReporting {
    if ($null -ne $phdProgressJob) {
        Stop-Job -Job $phdProgressJob -ErrorAction SilentlyContinue
        Remove-Job -Job $phdProgressJob -Force -ErrorAction SilentlyContinue
    }

    $terminal = @{
        Profile = "bowaka-long-study"
        RunId = $phdRunId
        EventType = "completed"
        Sequence = 2147483647
        Summary = $phdSummary
        OutDir = $phdOutbox
    }
    switch ($phdOutcome) {
        "success" {
            $terminal.SchedulerState = "COMPLETED"
            $terminal.DomainOutcome = "HEALTHY"
            $terminal.Validity = "VALID"
            $terminal.Coverage = "COMPLETE"
            $terminal.Severity = "INFO"
        }
        "skipped" {
            $terminal.SchedulerState = "SKIPPED"
            $terminal.DomainOutcome = "NOT_APPLICABLE"
            $terminal.Validity = "VALID"
            $terminal.Coverage = "NONE"
            $terminal.Severity = "INFO"
        }
        "dry-run" {
            $terminal.SchedulerState = "SKIPPED"
            $terminal.DomainOutcome = "NOT_APPLICABLE"
            $terminal.Validity = "VALID"
            $terminal.Coverage = "PARTIAL"
            $terminal.Severity = "INFO"
        }
        default {
            $terminal.SchedulerState = "FAILED"
            $terminal.DomainOutcome = "UNKNOWN"
            $terminal.Validity = "UNKNOWN"
            $terminal.Coverage = "PARTIAL"
            $terminal.Severity = "CRITICAL"
            $terminal.ActionRequired = $true
            $terminal.DedupKey = "bowaka:long-study:execution-or-result-failure"
            $terminal.EvidenceRefs = @("bowaka weekly study latest log")
        }
    }
    Publish-ProjectHealthSafely $terminal
}

Publish-ProjectHealthSafely @{
    Profile = "bowaka-long-study"
    RunId = $phdRunId
    EventType = "started"
    Sequence = 0
    SchedulerState = "RUNNING"
    DomainOutcome = "UNKNOWN"
    Validity = "VALID"
    Coverage = "NONE"
    Severity = "INFO"
    Summary = "Bowaka weekly long study started."
    OutDir = $phdOutbox
}

try {
    $phdProgressJob = Start-Job -ScriptBlock {
        param($Publisher, $Outbox, $RunId, $StartedAt)
        $sequence = 0
        while ($true) {
            Start-Sleep -Seconds 900
            $sequence += 1
            $elapsedMinutes = [int][Math]::Floor(([DateTimeOffset]::UtcNow - [DateTimeOffset]$StartedAt).TotalMinutes)
            try {
                & $Publisher `
                    -Profile bowaka-long-study `
                    -RunId $RunId `
                    -EventType progress `
                    -Sequence $sequence `
                    -SchedulerState RUNNING `
                    -DomainOutcome UNKNOWN `
                    -Validity VALID `
                    -Coverage PARTIAL `
                    -Severity INFO `
                    -Summary "Bowaka weekly long study is still running after $elapsedMinutes minute(s)." `
                    -Progress @{ current = $elapsedMinutes; unit = "elapsed minutes"; message = "The original study process is still running." } `
                    -OutDir $Outbox | Out-Null
            } catch {
                # Delivery remains decoupled; a later terminal event and the
                # producer outbox make reporting failure visible without
                # changing the study.
            }
        }
    } -ArgumentList $phdPublisher, $phdOutbox, $phdRunId, $phdStartedAt.ToString("o")
} catch {
    Write-Warning "Could not start the Project Health progress reporter; the Bowaka study will continue unchanged: $($_.Exception.Message)"
}

Log "=== run_weekly_study start (DryRun=$DryRun) ==="

if (-not (Test-Path -LiteralPath $lifecycleScript)) {
    Log "FATAL: Docker lifecycle helper is missing: $lifecycleScript"
    $phdSummary = "Bowaka weekly long study could not start because its Docker lifecycle helper was missing."
    Complete-ProjectHealthReporting
    exit 1
}
. $lifecycleScript
$dockerLogger = { param([string]$message) Log $message }

try {
    # The normal path claims the wrapper's handoff.  A manual invocation has
    # no handoff, so it creates and owns a complete lifecycle transaction.
    $lifecycle = Claim-WeeklyDockerLifecycle `
        -StatePath $lifecycleStatePath `
        -Logger $dockerLogger

    if ($null -eq $lifecycle) {
        $existingLifecycle = Read-WeeklyDockerLifecycleState -StatePath $lifecycleStatePath
        if ($null -ne $existingLifecycle) {
            $ownerStillRunning = $false
            if ($existingLifecycle.owner_pid -and ([int]$existingLifecycle.owner_pid -ne $PID)) {
                $ownerStillRunning = $null -ne (Get-Process -Id ([int]$existingLifecycle.owner_pid) -ErrorAction SilentlyContinue)
            }
            if ($ownerStillRunning) {
                $dockerCleanupSuppressed = $true
                Log "FATAL: Docker lifecycle run $($existingLifecycle.run_id) is already owned by live process $($existingLifecycle.owner_pid); refusing a concurrent study."
                $phdSummary = "Bowaka weekly long study refused to start because a live process already owned Docker lifecycle cleanup."
                exit 1
            }
            Log "Recovering abandoned Docker lifecycle run $($existingLifecycle.run_id) before this manual/unclaimed study starts."
            Restore-WeeklyDockerLifecycle `
                -StatePath $lifecycleStatePath `
                -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
                -DesktopStopTimeoutSeconds $DockerDesktopStopTimeoutSec `
                -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
                -Logger $dockerLogger
        }

        $lifecycle = Initialize-WeeklyDockerLifecycle `
            -RepoRoot $repo `
            -ComposeFile $composeFile `
            -StatePath $lifecycleStatePath `
            -CleanupOwner "study" `
            -JupyterContainer $Container `
            -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
            -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
            -Logger $dockerLogger
        Log "No wrapper handoff was present; this study owns lifecycle run $($lifecycle.run_id)."
    }

# --- container up? -----------------------------------------------------------
$running = docker ps --filter "name=$Container" --filter "status=running" --format "{{.Names}}"
if ($running -ne $Container) {
    Log "FATAL: container '$Container' not running -- study not launched."
    $phdSummary = "Bowaka weekly long study could not start because its required container was not running."
    exit 1
}

# --- STEP 0: study guard ------------------------------------------------------
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$guardOut = (docker exec $Container bash -lc "cd /quants-lab && $Python scripts/check_study_active.py" 2>&1 | Out-String).Trim()
$guardRc  = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
Log "Study guard: rc=$guardRc | $guardOut"
if (-not (($guardRc -eq 1) -and ($guardOut -match '-> IDLE'))) {
    Log "A study/sweep is already active (or the guard is inconclusive) -- NOT launching another. xmrig untouched."
    $phdOutcome = "skipped"
    $phdSummary = "Bowaka weekly long study was not launched because another study was active or the concurrency guard was inconclusive."
    exit 0
}

# --- STEP 1: notebook-10 readiness gate ---------------------------------------
$readyCmd = "cd $labDir && PYTHONPATH=src:../bowaka_common/src MARKET_DATA_ROOT=/opt/market_data_cache $Python scripts/check_nb10_ready.py"
$ErrorActionPreference = "Continue"
$readyOut = (docker exec $Container bash -lc $readyCmd 2>&1 | Out-String).Trim()
$readyRc  = $LASTEXITCODE
$ErrorActionPreference = $prevEAP
$readyOut -split "`n" | ForEach-Object { Log ("  " + $_.Trim()) }
if ($readyRc -ne 0) {
    Set-Content -LiteralPath $failFlag -Value "run_weekly_study $ts aborted: notebook-10 readiness gate FAILED (rc=$readyRc) -- see run_weekly_study_$ts.log. xmrig untouched; no study launched."
    Log "NOT READY -- study not launched, xmrig untouched. Wrote $failFlag."
    $phdSummary = "Bowaka weekly long study failed its readiness gate and was not launched."
    exit 1
}

# --- STEP 2: stop xmrig -------------------------------------------------------
$procName = [System.IO.Path]::GetFileNameWithoutExtension($XmrigExe)
$xmrigProc = Get-Process -Name $procName -ErrorAction SilentlyContinue
$xmrigWasRunning = $null -ne $xmrigProc
Log "xmrig ($procName): $(if ($xmrigWasRunning) { 'RUNNING (pid ' + (($xmrigProc | Select-Object -First 1).Id) + ') -- will stop for the study and restart after' } else { 'not running -- nothing to stop; will NOT auto-start it after' })"

if ($DryRun) {
    Log "(DryRun) Would $(if ($xmrigWasRunning) {'stop xmrig, '} )launch papermill:"
    Log "(DryRun)   $workloadCommand (pruningWeekend=$pruningWeekend)"
    Log "=== run_weekly_study end (DryRun) ==="
    $phdOutcome = "dry-run"
    $phdSummary = "Bowaka weekly long study dry run completed without launching the workload."
    exit 0
}

if ($xmrigWasRunning) {
    try {
        Stop-Process -Name $procName -Force -ErrorAction Stop
    } catch {
        Set-Content -LiteralPath $failFlag -Value "run_weekly_study $ts aborted: could not stop xmrig ($($_.Exception.Message)) -- is the task running elevated (RunLevel Highest)? No study launched."
        Log "FATAL: could not stop xmrig: $($_.Exception.Message) -- aborting (a study racing the miner ~doubles runtime). Wrote $failFlag."
        $phdSummary = "Bowaka weekly long study could not safely stop the competing miner and was not launched."
        exit 1
    }
    Start-Sleep -Seconds 5
    if (Get-Process -Name $procName -ErrorAction SilentlyContinue) {
        Set-Content -LiteralPath $failFlag -Value "run_weekly_study $ts aborted: xmrig survived Stop-Process. No study launched."
        Log "FATAL: xmrig still running after Stop-Process -- aborting. Wrote $failFlag."
        $phdSummary = "Bowaka weekly long study aborted because the competing miner remained active."
        exit 1
    }
    Log "xmrig stopped."
}

# --- STEP 3: papermill (blocking; the aux task allows 100h) --------------------
$null = New-Item -ItemType Directory -Force -Path (Join-Path $repo "research_notebooks\bowaka_v2_lab\notebooks\runs")
$inner = @"
set -euo pipefail
export MARKET_DATA_ROOT=/opt/market_data_cache
cd $labDir
$workloadCommand
"@
$inner = $inner -replace "`r", ""
Log "Launching weekly workload (pruningWeekend=$pruningWeekend): $workloadCommand"
Log "Watch live: http://127.0.0.1:8888/lab/tree/$nbOutRel  (READ-ONLY: use File > Reload Notebook from Disk to refresh; do NOT save from Jupyter -- papermill owns the file). Long cells autosave partial output every ~30s; cell prints also stream into this log."
$code = 1
try {
    # 2026-07-01 incident class: native stderr in a pipeline under EAP='Stop'
    # kills the script while the container process lives. Judge by exit code.
    $ErrorActionPreference = "Continue"
    docker exec $Container bash -lc $inner 2>&1 | Tee-Object -FilePath $hostLog -Append
    $code = $LASTEXITCODE
    $ErrorActionPreference = $prevEAP
} finally {
    # --- STEP 4: restart xmrig (success, failure, or exception) ---------------
    if ($xmrigWasRunning) {
        try {
            Start-Process -FilePath (Join-Path $XmrigDir $XmrigExe) -WorkingDirectory $XmrigDir -WindowStyle Minimized
            Start-Sleep -Seconds 5
            if (Get-Process -Name $procName -ErrorAction SilentlyContinue) {
                Log "xmrig restarted from $XmrigDir."
            } else {
                Log "WARNING: xmrig restart did not produce a running process -- start it by hand from $XmrigDir."
            }
        } catch {
            Log "WARNING: xmrig restart FAILED: $($_.Exception.Message) -- start it by hand from $XmrigDir."
        }
    } else {
        Log "xmrig was not running before the study -- leaving it off."
    }
}

if ($code -ne 0) {
    Set-Content -LiteralPath $failFlag -Value "Weekly notebook-10 study FAILED $ts (papermill exit $code). Executed-so-far notebook: $nbOutRel ; log: run_weekly_study_$ts.log"
    Log "FATAL: papermill exited $code -- wrote $failFlag. The partially-executed notebook (with the error cell) is at $nbOutRel."
    $phdSummary = "Bowaka weekly long study workload failed; owner review is required."
    exit $code
}
if (Test-Path -LiteralPath $failFlag) { Remove-Item -LiteralPath $failFlag -Force; Log "Cleared $failFlag." }
Log "Weekly study COMPLETE. Executed notebook: $nbOutRel (open it in Jupyter for full cell outputs)."
Log "=== run_weekly_study workload DONE -- restoring Docker lifecycle ==="
$phdOutcome = "success"
$phdSummary = "Bowaka weekly long study completed and restored its prior workload state."
exit 0
} finally {
    if (-not $dockerCleanupSuppressed -and (Test-Path -LiteralPath $lifecycleStatePath)) {
        $finalState = Read-WeeklyDockerLifecycleState -StatePath $lifecycleStatePath
        if (($null -ne $finalState) -and
            ($finalState.cleanup_owner -eq "study") -and
            ([int]$finalState.owner_pid -eq $PID)) {
            try {
                Restore-WeeklyDockerLifecycle `
                    -StatePath $lifecycleStatePath `
                    -DesktopStartTimeoutSeconds $DockerDesktopStartTimeoutSec `
                    -DesktopStopTimeoutSeconds $DockerDesktopStopTimeoutSec `
                    -ComposeStartTimeoutSeconds $ComposeStartTimeoutSec `
                    -Logger $dockerLogger
                Log "=== run_weekly_study DONE -- Docker state restored ==="
            } catch {
                Log "FATAL: Docker lifecycle restoration failed: $($_.Exception.Message). State retained at $lifecycleStatePath for recovery on the next run."
                $phdOutcome = "failure"
                $phdSummary = "Bowaka weekly long study ended with a Docker lifecycle restoration failure; owner review is required."
                $phdCleanupException = $_.Exception
            }
        } else {
            Log "Docker lifecycle state is not owned by this study process; leaving it untouched."
        }
    }
    Complete-ProjectHealthReporting
    if ($null -ne $phdCleanupException) { throw $phdCleanupException }
}

# ------------------------------------------------------------------------------
# REGISTER the on-demand aux task (one-time; RunLevel Highest so an elevated
# xmrig can be stopped; 100h limit for the 20-60h study + sweep):
#
#   $pwsh = (Get-Command pwsh).Source
#   $act  = New-ScheduledTaskAction -Execute $pwsh -Argument '-NoProfile -ExecutionPolicy Bypass -File "E:\tradingsoftware\quants-lab\run_weekly_study.ps1"'
#   $prn  = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
#   $set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 100) -DontStopOnIdleEnd -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
#   Register-ScheduledTask -TaskName "bowaka_v2 weekly study run" -Action $act -Principal $prn -Settings $set -Force
#
# (No trigger: STEP 6 of scheduled_weekly_refresh.ps1 starts it, or run it by
#  hand with Start-ScheduledTask. Docker Desktop/the Compose stack may be off;
#  the script starts and later restores them.)
# ------------------------------------------------------------------------------
