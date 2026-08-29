"""Behavior tests for the Windows weekly Docker lifecycle transaction.

The production helper deliberately routes every Docker CLI call through one
PowerShell function.  These tests replace that function with an in-memory fake,
so they prove startup/restoration semantics without touching Docker Desktop on
the test host.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts" / "windows_docker_lifecycle.ps1"
WRAPPER = REPO_ROOT / "scheduled_weekly_refresh.ps1"
STUDY_RUNNER = REPO_ROOT / "run_weekly_study.ps1"


def _pwsh() -> str:
    executable = shutil.which("pwsh")
    if not executable:
        pytest.skip("PowerShell 7 (pwsh) is required for lifecycle tests")
    return executable


def _run_fake_lifecycle(
    tmp_path: Path,
    *,
    engine_running: bool,
    container_states: dict[str, tuple[bool, bool]],
    exercise_handoff: bool = False,
) -> dict:
    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text("name: lifecycle-test\nservices: {}\n", encoding="utf-8")
    state_file = tmp_path / "lifecycle.json"

    initial = {
        name: {"exists": exists, "running": running}
        for name, (exists, running) in container_states.items()
    }
    script = rf"""
$ErrorActionPreference = 'Stop'
. '{HELPER.as_posix()}'

$script:fakeEngine = ${str(engine_running).lower()}
$script:containers = @{{}}
$initial = ConvertFrom-Json @'
{json.dumps(initial)}
'@ -AsHashtable
foreach ($name in $initial.Keys) {{
    $script:containers[$name] = @{{
        exists = [bool]$initial[$name].exists
        running = [bool]$initial[$name].running
    }}
}}

function New-FakeResult([int]$Code, [string]$Output = '') {{
    return [PSCustomObject]@{{ ExitCode = $Code; Output = $Output }}
}}

function Get-FakeContainerForService([string]$Service) {{
    switch ($Service) {{
        'optuna-postgres' {{ return 'ql-optuna-postgres' }}
        'optuna-dashboard' {{ return 'ql-optuna-dashboard' }}
        'quantslab-jupyter' {{ return 'ql-jupyter' }}
        default {{ throw "unknown fake service: $Service" }}
    }}
}}

function Invoke-WeeklyDockerCommand {{
    param([Parameter(Mandatory)][string[]] $Arguments)
    $verb = $Arguments[0]
    if ($verb -eq 'info') {{
        if ($script:fakeEngine) {{ return New-FakeResult 0 '29.0.0' }}
        return New-FakeResult 1 'engine off'
    }}
    if ($verb -eq 'desktop') {{
        if ($Arguments[1] -eq 'start') {{ $script:fakeEngine = $true; return New-FakeResult 0 }}
        if ($Arguments[1] -eq 'stop') {{ $script:fakeEngine = $false; return New-FakeResult 0 }}
    }}
    if (-not $script:fakeEngine) {{ return New-FakeResult 1 'engine off' }}
    if ($verb -eq 'inspect') {{
        $name = $Arguments[-1]
        if (-not $script:containers.ContainsKey($name) -or -not $script:containers[$name].exists) {{
            return New-FakeResult 1 'not found'
        }}
        if ($Arguments -contains '{{{{.State.Running}}}}') {{
            return New-FakeResult 0 $(if ($script:containers[$name].running) {{ 'true' }} else {{ 'false' }})
        }}
        return New-FakeResult 0 "/$name"
    }}
    if ($verb -eq 'stop') {{
        $name = $Arguments[-1]
        $script:containers[$name].running = $false
        return New-FakeResult 0 $name
    }}
    if ($verb -eq 'compose') {{
        $upIndex = [array]::IndexOf($Arguments, 'up')
        $rmIndex = [array]::IndexOf($Arguments, 'rm')
        if ($upIndex -ge 0) {{
            $knownServices = @('optuna-postgres', 'optuna-dashboard', 'quantslab-jupyter')
            $requested = @($Arguments | Where-Object {{ $_ -in $knownServices }})
            if ($requested.Count -eq 0) {{ $requested = $knownServices }}
            foreach ($service in $requested) {{
                $name = Get-FakeContainerForService $service
                if (-not $script:containers.ContainsKey($name)) {{
                    $script:containers[$name] = @{{ exists = $true; running = $false }}
                }}
                $script:containers[$name].exists = $true
                $script:containers[$name].running = $true
            }}
            return New-FakeResult 0 'started'
        }}
        if ($rmIndex -ge 0) {{
            $service = $Arguments[-1]
            $name = Get-FakeContainerForService $service
            $script:containers[$name].running = $false
            $script:containers[$name].exists = $false
            return New-FakeResult 0 'removed'
        }}
    }}
    throw "unhandled fake docker command: $($Arguments -join ' ')"
}}

$state = Initialize-WeeklyDockerLifecycle `
    -RepoRoot '{tmp_path.as_posix()}' `
    -ComposeFile '{compose_file.as_posix()}' `
    -StatePath '{state_file.as_posix()}' `
    -CleanupOwner 'wrapper' `
    -DesktopStartTimeoutSeconds 2 `
    -ComposeStartTimeoutSeconds 2

if (${str(exercise_handoff).lower()}) {{
    $pending = Set-WeeklyDockerLifecycleHandoffPending -StatePath '{state_file.as_posix()}'
    $claimed = Claim-WeeklyDockerLifecycle -StatePath '{state_file.as_posix()}'
    if ($null -eq $claimed -or $claimed.cleanup_owner -ne 'study') {{
        throw 'handoff was not claimed by study'
    }}
}}

Restore-WeeklyDockerLifecycle `
    -StatePath '{state_file.as_posix()}' `
    -DesktopStartTimeoutSeconds 2 `
    -DesktopStopTimeoutSeconds 2 `
    -ComposeStartTimeoutSeconds 2

$out = [ordered]@{{
    engine = $script:fakeEngine
    state_file_exists = Test-Path -LiteralPath '{state_file.as_posix()}'
    containers = [ordered]@{{}}
}}
foreach ($name in @('ql-optuna-postgres', 'ql-optuna-dashboard', 'ql-jupyter')) {{
    $out.containers[$name] = $script:containers[$name]
}}
$out | ConvertTo-Json -Depth 5 -Compress
"""
    script_file = tmp_path / "exercise_lifecycle.ps1"
    script_file.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [_pwsh(), "-NoProfile", "-File", str(script_file)],
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr + "\n" + completed.stdout
    output_lines = [line for line in completed.stdout.splitlines() if line.startswith("{")]
    assert output_lines, completed.stderr + "\n" + completed.stdout
    return json.loads(output_lines[-1])


def test_initially_off_is_started_then_returned_off(tmp_path: Path) -> None:
    result = _run_fake_lifecycle(
        tmp_path,
        engine_running=False,
        container_states={
            "ql-optuna-postgres": (True, False),
            "ql-optuna-dashboard": (True, False),
            "ql-jupyter": (True, False),
        },
    )
    assert result["engine"] is False
    assert result["state_file_exists"] is False
    assert all(not state["running"] for state in result["containers"].values())


def test_containers_created_for_run_are_removed_without_touching_volumes(
    tmp_path: Path,
) -> None:
    result = _run_fake_lifecycle(
        tmp_path,
        engine_running=False,
        container_states={
            "ql-optuna-postgres": (False, False),
            "ql-optuna-dashboard": (False, False),
            "ql-jupyter": (False, False),
        },
    )
    assert result["engine"] is False
    assert result["state_file_exists"] is False
    assert all(not state["exists"] for state in result["containers"].values())


def test_initially_on_restores_each_service_independently(tmp_path: Path) -> None:
    result = _run_fake_lifecycle(
        tmp_path,
        engine_running=True,
        container_states={
            "ql-optuna-postgres": (True, True),
            "ql-optuna-dashboard": (True, False),
            "ql-jupyter": (True, False),
        },
    )
    assert result["engine"] is True
    assert result["containers"]["ql-optuna-postgres"]["running"] is True
    assert result["containers"]["ql-optuna-dashboard"]["running"] is False
    assert result["containers"]["ql-jupyter"]["running"] is False


def test_already_running_environment_is_left_running(tmp_path: Path) -> None:
    result = _run_fake_lifecycle(
        tmp_path,
        engine_running=True,
        container_states={
            "ql-optuna-postgres": (True, True),
            "ql-optuna-dashboard": (True, True),
            "ql-jupyter": (True, True),
        },
    )
    assert result["engine"] is True
    assert all(state["running"] for state in result["containers"].values())


def test_wrapper_to_study_handoff_keeps_restoration_working(tmp_path: Path) -> None:
    result = _run_fake_lifecycle(
        tmp_path,
        engine_running=False,
        container_states={
            "ql-optuna-postgres": (True, False),
            "ql-optuna-dashboard": (True, False),
            "ql-jupyter": (True, False),
        },
        exercise_handoff=True,
    )
    assert result["engine"] is False
    assert result["state_file_exists"] is False


@pytest.mark.parametrize("script", [HELPER, WRAPPER, STUDY_RUNNER])
def test_powershell_scripts_parse(script: Path) -> None:
    command = rf"""
$errors = $null
$tokens = $null
[System.Management.Automation.Language.Parser]::ParseFile(
    '{script.as_posix()}', [ref]$tokens, [ref]$errors
) > $null
if ($errors.Count -gt 0) {{
    $errors | ForEach-Object {{ Write-Error $_.Message }}
    exit 1
}}
"""
    completed = subprocess.run(
        [_pwsh(), "-NoProfile", "-Command", "-"],
        input=command,
        text=True,
        capture_output=True,
        cwd=REPO_ROOT,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr + "\n" + completed.stdout
