"""Smoke test for the per-trial benchmark harness (wf scan-matrix speedup P3).

The benchmark itself runs a real study (needs a built matrix + lake — an
operator step), so CI only asserts the module is import-clean and its CLI
parses, without executing a study.
"""
from __future__ import annotations

import importlib.util
import copy
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[3]
    / "scripts" / "benchmark_walkforward_trial.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "benchmark_walkforward_trial", _SCRIPT,
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_exists():
    assert _SCRIPT.is_file()


def test_import_clean():
    mod = _load_module()
    assert hasattr(mod, "main")
    assert callable(mod.main)
    # the heavy study import must be deferred (module import must not need the
    # lab runtime), so these helpers are present at import time.
    assert hasattr(mod, "_parse_args")
    assert mod.TARGET_SECONDS_PER_TRIAL == 180.0


def test_help_exits_zero():
    mod = _load_module()
    with pytest.raises(SystemExit) as exc:
        mod._parse_args(["--help"])
    assert exc.value.code == 0


def test_args_parse_defaults():
    mod = _load_module()
    args = mod._parse_args([])
    assert args.n_trials == 8
    assert args.legacy is False
    assert args.target_trials == 5000
    assert "matrix" in args.config


def test_benchmark_isolates_study_and_reads_only_its_own_profile(tmp_path, monkeypatch):
    import yaml
    import bowaka_v2_lab.config as config_module
    from bowaka_v2_lab.optuna import walkforward_runner
    module = _load_module()
    cfg = {"paths": {"artifact_root": str(tmp_path), "lab_root": str(tmp_path), "data_root": str(tmp_path)},
           "optuna": {"n_jobs": 2, "study_name_suffix": "production"}}
    before = copy.deepcopy(cfg)
    monkeypatch.setattr(config_module, "load_config", lambda path: cfg)
    calls = []
    def run(path, **kwargs):
        resolved = yaml.safe_load(Path(path).read_text())
        calls.append(resolved)
        profile = Path(resolved["paths"]["artifact_root"]) / "optuna" / "specific__phase_profile.json"
        profile.parent.mkdir(parents=True)
        profile.write_text(json.dumps({"phase_seconds": {"optuna_optimize": 10},
                                       "counters": {"matrix_scans_evaluated": 2},
                                       "worker_counters": {"matrix_scans_evaluated": 4}}))
        return {"status": "ok", "study_name": "specific", "n_trials_completed": 2,
                "phase_profile_path": str(profile)}
    monkeypatch.setattr(walkforward_runner, "run_walkforward_study", run)
    for _ in range(2):
        result = module._run_and_profile(tmp_path / "source.yml", n_trials=2, allow_smoke=False, label="matrix")
        assert result["per_trial_seconds"] == 5
        assert result["matrix_scans_evaluated"] == 6
    assert cfg == before
    assert calls[0]["optuna"]["study_name_suffix"] != calls[1]["optuna"]["study_name_suffix"]
    assert all(c["optuna"]["study_name_suffix"].startswith("benchmark_matrix_") for c in calls)


def test_benchmark_refuses_zero_completed_trial_projection(tmp_path, monkeypatch):
    import bowaka_v2_lab.config as config_module
    from bowaka_v2_lab.optuna import walkforward_runner
    module = _load_module()
    monkeypatch.setattr(config_module, "load_config", lambda path: {"paths": {
        "artifact_root": str(tmp_path), "lab_root": str(tmp_path), "data_root": str(tmp_path)}})
    monkeypatch.setattr(walkforward_runner, "run_walkforward_study", lambda *a, **kw: {
        "status": "failed", "n_trials_completed": 0})
    with pytest.raises(RuntimeError, match="refusing"):
        module._run_and_profile(tmp_path / "source.yml", n_trials=8, allow_smoke=False, label="matrix")
