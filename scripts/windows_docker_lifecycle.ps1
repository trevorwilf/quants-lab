#!/usr/bin/env pwsh
<#
.SYNOPSIS
  Transactional Docker Desktop + Quants Lab Compose lifecycle helpers.

.DESCRIPTION
  The weekly refresh and detached study are two different Windows scheduled
  tasks, but together they are one workload.  These helpers snapshot the
  machine-level Docker state and the running state of every Quants Lab service,
  start only what the workload needs, persist cleanup ownership across the task
  boundary, and restore the original state after the last task finishes.

  The state file is deliberately durable.  If Task Scheduler, a reboot, or a
  hard process kill prevents a finally block from running, the next invocation
  can see the abandoned transaction and restore it before doing new work.

  This file is dot-sourced by scheduled_weekly_refresh.ps1 and
  run_weekly_study.ps1.  It performs no work merely by being loaded.
#>

function Invoke-WeeklyDockerLog {
    param(
        [scriptblock] $Logger,
        [string] $Message
    )
    if ($null -ne $Logger) {
        & $Logger $Message
    } else {
        Write-Host $Message
    }
}

function Invoke-WeeklyDockerCommand {
    <#
      Run the Docker CLI without allowing native stderr to become a terminating
      PowerShell error.  All callers make decisions from ExitCode, never from
      whether a command happened to write diagnostic text to stderr.

      Kept as a separate function so lifecycle behavior can be tested with an
      in-memory fake Docker engine without starting the real Docker Desktop.
    #>
    param([Parameter(Mandatory)][string[]] $Arguments)

    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = (& docker @Arguments 2>&1 | Out-String).Trim()
        $code = $LASTEXITCODE
    } catch {
        $output = $_.Exception.Message
        $code = 127
    } finally {
        $ErrorActionPreference = $previousEap
    }
    return [PSCustomObject]@{
        ExitCode = [int]$code
        Output = [string]$output
    }
}

function Test-WeeklyDockerEngine {
    $result = Invoke-WeeklyDockerCommand -Arguments @(
        "info", "--format", "{{.ServerVersion}}"
    )
    return $result.ExitCode -eq 0
}

function Test-WeeklyDockerContainerExists {
    param([Parameter(Mandatory)][string] $ContainerName)
    $result = Invoke-WeeklyDockerCommand -Arguments @(
        "inspect", "--format", "{{.Name}}", $ContainerName
    )
    return $result.ExitCode -eq 0
}

function Test-WeeklyDockerContainerRunning {
    param([Parameter(Mandatory)][string] $ContainerName)
    $result = Invoke-WeeklyDockerCommand -Arguments @(
        "inspect", "--format", "{{.State.Running}}", $ContainerName
    )
    return (($result.ExitCode -eq 0) -and ($result.Output.Trim() -eq "true"))
}

function Wait-WeeklyDockerEngine {
    param(
        [Parameter(Mandatory)][bool] $Running,
        [int] $TimeoutSeconds = 300,
        [int] $PollSeconds = 5
    )

    $deadline = (Get-Date).AddSeconds([Math]::Max(1, $TimeoutSeconds))
    do {
        if ((Test-WeeklyDockerEngine) -eq $Running) {
            return $true
        }
        Start-Sleep -Seconds ([Math]::Max(1, $PollSeconds))
    } while ((Get-Date) -lt $deadline)
    return $false
}

function Write-WeeklyDockerLifecycleState {
    param(
        [Parameter(Mandatory)] $State,
        [Parameter(Mandatory)][string] $StatePath
    )

    $State.updated_at = (Get-Date).ToUniversalTime().ToString("o")
    $parent = Split-Path -Parent $StatePath
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        $null = New-Item -ItemType Directory -Force -Path $parent
    }
    $tmp = "$StatePath.tmp.$PID"
    $State | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $tmp -Encoding utf8
    Move-Item -LiteralPath $tmp -Destination $StatePath -Force
}

function Read-WeeklyDockerLifecycleState {
    param([Parameter(Mandatory)][string] $StatePath)
    if (-not (Test-Path -LiteralPath $StatePath)) {
        return $null
    }
    try {
        return Get-Content -Raw -LiteralPath $StatePath | ConvertFrom-Json
    } catch {
        throw "Docker lifecycle state is unreadable at '$StatePath': $($_.Exception.Message)"
    }
}

function Get-WeeklyDockerServices {
    param([string] $JupyterContainer = "ql-jupyter")
    return @(
        [PSCustomObject]@{ Service = "optuna-postgres"; Container = "ql-optuna-postgres" },
        [PSCustomObject]@{ Service = "optuna-dashboard"; Container = "ql-optuna-dashboard" },
        [PSCustomObject]@{ Service = "quantslab-jupyter"; Container = $JupyterContainer }
    )
}

function Start-WeeklyDockerDesktop {
    param(
        [int] $TimeoutSeconds = 300,
        [scriptblock] $Logger
    )

    Invoke-WeeklyDockerLog $Logger "Docker engine is off -- starting Docker Desktop (timeout ${TimeoutSeconds}s)."
    $result = Invoke-WeeklyDockerCommand -Arguments @(
        "desktop", "start", "--timeout", [string]$TimeoutSeconds
    )
    if ($result.ExitCode -ne 0) {
        throw "Docker Desktop start failed (exit $($result.ExitCode)): $($result.Output)"
    }
    if (-not (Wait-WeeklyDockerEngine -Running $true -TimeoutSeconds $TimeoutSeconds)) {
        throw "Docker Desktop reported start success, but the engine did not become ready within ${TimeoutSeconds}s."
    }
    Invoke-WeeklyDockerLog $Logger "Docker Desktop engine is ready."
}

function Stop-WeeklyDockerDesktop {
    param(
        [int] $TimeoutSeconds = 180,
        [scriptblock] $Logger
    )

    Invoke-WeeklyDockerLog $Logger "Docker Desktop was off before this workload -- stopping it (timeout ${TimeoutSeconds}s)."
    $result = Invoke-WeeklyDockerCommand -Arguments @(
        "desktop", "stop", "--timeout", [string]$TimeoutSeconds
    )
    if ($result.ExitCode -ne 0) {
        throw "Docker Desktop stop failed (exit $($result.ExitCode)): $($result.Output)"
    }
    if (-not (Wait-WeeklyDockerEngine -Running $false -TimeoutSeconds $TimeoutSeconds)) {
        throw "Docker Desktop reported stop success, but the engine was still reachable after ${TimeoutSeconds}s."
    }
    Invoke-WeeklyDockerLog $Logger "Docker Desktop is back to its original off state."
}

function Initialize-WeeklyDockerLifecycle {
    param(
        [Parameter(Mandatory)][string] $RepoRoot,
        [Parameter(Mandatory)][string] $ComposeFile,
        [Parameter(Mandatory)][string] $StatePath,
        [ValidateSet("wrapper", "study")][string] $CleanupOwner = "wrapper",
        [string] $JupyterContainer = "ql-jupyter",
        [int] $DesktopStartTimeoutSeconds = 300,
        [int] $ComposeStartTimeoutSeconds = 600,
        [scriptblock] $Logger
    )

    if (Test-Path -LiteralPath $StatePath) {
        throw "A Docker lifecycle transaction already exists at '$StatePath'. Restore or claim it before starting another."
    }
    if (-not (Test-Path -LiteralPath $ComposeFile)) {
        throw "Quants Lab Compose file not found: $ComposeFile"
    }

    $engineWasRunning = Test-WeeklyDockerEngine
    $state = [PSCustomObject]@{
        schema_version = 1
        run_id = [guid]::NewGuid().ToString("N")
        created_at = (Get-Date).ToUniversalTime().ToString("o")
        updated_at = (Get-Date).ToUniversalTime().ToString("o")
        phase = "captured"
        cleanup_owner = $CleanupOwner
        owner_pid = $PID
        docker_engine_was_running = [bool]$engineWasRunning
        docker_engine_started_by_run = $false
        repo_root = [IO.Path]::GetFullPath($RepoRoot)
        compose_file = [IO.Path]::GetFullPath($ComposeFile)
        jupyter_container = $JupyterContainer
        services = @()
        last_error = $null
        handoff_requested_at = $null
        claimed_at = $null
    }
    # Persist intent before the first mutation so an interrupted Desktop start
    # still leaves enough information for the next run to restore it.
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath

    if (-not $engineWasRunning) {
        Start-WeeklyDockerDesktop -TimeoutSeconds $DesktopStartTimeoutSeconds -Logger $Logger
        $state.docker_engine_started_by_run = $true
        $state.phase = "engine_started"
        Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
    } else {
        Invoke-WeeklyDockerLog $Logger "Docker Desktop was already running -- it will be left running after the workload."
    }

    $snapshots = @()
    foreach ($service in (Get-WeeklyDockerServices -JupyterContainer $JupyterContainer)) {
        $exists = Test-WeeklyDockerContainerExists -ContainerName $service.Container
        $running = $exists -and (Test-WeeklyDockerContainerRunning -ContainerName $service.Container)
        # When the engine itself was off, every service was effectively off.
        # Docker restart policies may have auto-started containers while Desktop
        # came up, so do not mistake that post-start state for the original state.
        if (-not $engineWasRunning) {
            $running = $false
        }
        $snapshots += [PSCustomObject]@{
            service = $service.Service
            container = $service.Container
            existed = [bool]$exists
            was_running = [bool]$running
            started_by_run = -not [bool]$running
        }
    }
    $state.services = $snapshots
    $state.phase = "services_captured"
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath

    $composeArgs = @(
        "compose", "--project-directory", $state.repo_root,
        "-f", $state.compose_file,
        "up", "-d", "--wait", "--wait-timeout", [string]$ComposeStartTimeoutSeconds,
        "--no-build", "--no-recreate"
    )
    Invoke-WeeklyDockerLog $Logger "Ensuring the Quants Lab Compose stack is running and healthy (timeout ${ComposeStartTimeoutSeconds}s)."
    $result = Invoke-WeeklyDockerCommand -Arguments $composeArgs
    if ($result.ExitCode -ne 0) {
        $state.phase = "startup_failed"
        $state.last_error = "compose up exit $($result.ExitCode): $($result.Output)"
        Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
        throw "Quants Lab Compose startup failed (exit $($result.ExitCode)): $($result.Output)"
    }
    if (-not (Test-WeeklyDockerContainerRunning -ContainerName $JupyterContainer)) {
        $state.phase = "startup_failed"
        $state.last_error = "required container '$JupyterContainer' is not running after compose up"
        Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
        throw "Required container '$JupyterContainer' is not running after Compose reported success."
    }

    $state.phase = "ready"
    $state.last_error = $null
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
    $started = @($state.services | Where-Object { $_.started_by_run } | ForEach-Object { $_.service })
    if ($started.Count -gt 0) {
        Invoke-WeeklyDockerLog $Logger ("Compose services started for this workload: " + ($started -join ", "))
    } else {
        Invoke-WeeklyDockerLog $Logger "All Quants Lab Compose services were already running; cleanup will leave them running."
    }
    return $state
}

function Set-WeeklyDockerLifecycleHandoffPending {
    param(
        [Parameter(Mandatory)][string] $StatePath,
        [scriptblock] $Logger
    )
    $state = Read-WeeklyDockerLifecycleState -StatePath $StatePath
    if ($null -eq $state) {
        throw "Cannot prepare Docker cleanup handoff: state file is missing at '$StatePath'."
    }
    if ($state.cleanup_owner -ne "wrapper") {
        throw "Cannot prepare Docker cleanup handoff: current owner is '$($state.cleanup_owner)', expected 'wrapper'."
    }
    $state.phase = "handoff_pending"
    $state.handoff_requested_at = (Get-Date).ToUniversalTime().ToString("o")
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
    Invoke-WeeklyDockerLog $Logger "Docker cleanup handoff is pending; the detached study must explicitly claim run $($state.run_id)."
    return $state
}

function Claim-WeeklyDockerLifecycle {
    param(
        [Parameter(Mandatory)][string] $StatePath,
        [scriptblock] $Logger
    )
    $state = Read-WeeklyDockerLifecycleState -StatePath $StatePath
    if ($null -eq $state) {
        return $null
    }
    if (($state.cleanup_owner -ne "wrapper") -or ($state.phase -ne "handoff_pending")) {
        return $null
    }
    $state.cleanup_owner = "study"
    $state.owner_pid = $PID
    $state.phase = "study_owned"
    $state.claimed_at = (Get-Date).ToUniversalTime().ToString("o")
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
    Invoke-WeeklyDockerLog $Logger "Detached study claimed Docker cleanup ownership for run $($state.run_id)."
    return $state
}

function Wait-WeeklyDockerLifecycleClaim {
    param(
        [Parameter(Mandatory)][string] $StatePath,
        [Parameter(Mandatory)][string] $RunId,
        [int] $TimeoutSeconds = 120,
        [int] $PollSeconds = 2
    )
    $deadline = (Get-Date).AddSeconds([Math]::Max(1, $TimeoutSeconds))
    do {
        $state = Read-WeeklyDockerLifecycleState -StatePath $StatePath
        if (($null -ne $state) -and
            ($state.run_id -eq $RunId) -and
            ($state.cleanup_owner -eq "study") -and
            ($state.phase -eq "study_owned")) {
            return $true
        }
        Start-Sleep -Seconds ([Math]::Max(1, $PollSeconds))
    } while ((Get-Date) -lt $deadline)
    return $false
}

function Restore-WeeklyDockerLifecycle {
    param(
        [Parameter(Mandatory)][string] $StatePath,
        [int] $DesktopStartTimeoutSeconds = 300,
        [int] $DesktopStopTimeoutSeconds = 180,
        [int] $ComposeStartTimeoutSeconds = 600,
        [scriptblock] $Logger
    )

    $state = Read-WeeklyDockerLifecycleState -StatePath $StatePath
    if ($null -eq $state) {
        return
    }

    $state.phase = "restoring"
    $state.last_error = $null
    Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
    Invoke-WeeklyDockerLog $Logger "Restoring the original Docker/Compose state for lifecycle run $($state.run_id)."

    try {
        $engineRunning = Test-WeeklyDockerEngine
        if (-not $engineRunning) {
            if (-not [bool]$state.docker_engine_was_running) {
                # The desired final machine state has already been reached.
                Remove-Item -LiteralPath $StatePath -Force
                Invoke-WeeklyDockerLog $Logger "Docker was originally off and is already off; lifecycle restoration is complete."
                return
            }
            Invoke-WeeklyDockerLog $Logger "Docker was originally running but is currently off -- restarting it to restore the original state."
            Start-WeeklyDockerDesktop -TimeoutSeconds $DesktopStartTimeoutSeconds -Logger $Logger
        }

        # Restore services that were originally running before stopping anything
        # that was originally off.  This makes an originally-on stack resilient
        # to a workload-side container failure while preserving mixed states.
        foreach ($service in @($state.services | Where-Object { [bool]$_.was_running })) {
            if (-not (Test-WeeklyDockerContainerRunning -ContainerName $service.container)) {
                Invoke-WeeklyDockerLog $Logger "Restoring originally-running service '$($service.service)'."
                $result = Invoke-WeeklyDockerCommand -Arguments @(
                    "compose", "--project-directory", $state.repo_root,
                    "-f", $state.compose_file,
                    "up", "-d", "--wait", "--wait-timeout", [string]$ComposeStartTimeoutSeconds,
                    "--no-build", "--no-recreate", $service.service
                )
                if ($result.ExitCode -ne 0) {
                    throw "Could not restore service '$($service.service)' (exit $($result.ExitCode)): $($result.Output)"
                }
            }
        }

        $servicesToStop = @($state.services | Where-Object { -not [bool]$_.was_running })
        [array]::Reverse($servicesToStop)
        foreach ($service in $servicesToStop) {
            if (Test-WeeklyDockerContainerRunning -ContainerName $service.container) {
                Invoke-WeeklyDockerLog $Logger "Stopping service '$($service.service)' because it was off before this workload."
                $result = Invoke-WeeklyDockerCommand -Arguments @(
                    "stop", "--time", "30", $service.container
                )
                if ($result.ExitCode -ne 0) {
                    throw "Could not stop container '$($service.container)' (exit $($result.ExitCode)): $($result.Output)"
                }
            }
            if (-not [bool]$service.existed) {
                # Return a service that did not exist to absence.  This never
                # removes volumes; compose rm only removes the stopped container.
                $result = Invoke-WeeklyDockerCommand -Arguments @(
                    "compose", "--project-directory", $state.repo_root,
                    "-f", $state.compose_file,
                    "rm", "-f", "-s", $service.service
                )
                if ($result.ExitCode -ne 0) {
                    throw "Could not remove newly-created service '$($service.service)' (exit $($result.ExitCode)): $($result.Output)"
                }
            }
        }

        if (-not [bool]$state.docker_engine_was_running) {
            Stop-WeeklyDockerDesktop -TimeoutSeconds $DesktopStopTimeoutSeconds -Logger $Logger
        } else {
            Invoke-WeeklyDockerLog $Logger "Docker Desktop was originally running -- leaving it running."
        }

        Remove-Item -LiteralPath $StatePath -Force
        Invoke-WeeklyDockerLog $Logger "Original Docker/Compose state restored; lifecycle state file cleared."
    } catch {
        $state = Read-WeeklyDockerLifecycleState -StatePath $StatePath
        if ($null -ne $state) {
            $state.phase = "restore_failed"
            $state.last_error = $_.Exception.Message
            Write-WeeklyDockerLifecycleState -State $state -StatePath $StatePath
        }
        throw
    }
}
