"""Isolation and behavior checks for the first paired dimension-pruning experiment."""
import copy
import importlib.util
import json
from types import SimpleNamespace
from pathlib import Path

import optuna
import pandas as pd
import pytest
import yaml

from bowaka_v2_lab.config.loader import load_config
from bowaka_v2_lab.optuna.dispatcher import OptunaStudy, build_study_name
from bowaka_v2_lab.optuna.search_space import resolve_search_space, suggest_params
from bowaka_v2_lab.optuna.walkforward_runner import apply_trial_params
from bowaka_v2_lab.sim.strategy_consumer import compute_target_notional
from bowaka_v2_lab.sim.exits import _walk_lot_exit_numpy, _walk_lot_exit_pandas
from tests.unit.test_exit_time_stop import _lot, _quiet_path_to

LAB = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pruning_experiment", LAB / "scripts/run_dimension_pruning_experiment.py")
experiment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(experiment)


def test_arm_configs_change_only_search_and_output_identity(tmp_path):
    base = load_config(LAB / "configs/_fastrealism_study.yml")
    original = copy.deepcopy(base)
    a = experiment.arm_config(base, "baseline30", tmp_path, "test")
    b = experiment.arm_config(base, "reduced28", tmp_path, "test")
    assert len(resolve_search_space(a["optuna"]["search_space_overrides"])) == 30
    assert len(resolve_search_space(b["optuna"]["search_space_overrides"])) == 28
    assert base == original
    for cfg in (a, b):
        cfg["paths"].pop("artifact_root")
        cfg["optuna"].pop("study_name_suffix")
        cfg["optuna"].pop("search_space_overrides")
    assert a == b


def test_frozen_values_remain_in_resolved_strategy():
    base = load_config(LAB / "configs/_fastrealism_study.yml")
    overrides = dict.fromkeys(experiment.FROZEN, "freeze")
    study = optuna.create_study()
    params = suggest_params(study.ask(), overrides=overrides)
    applied = apply_trial_params(base, params)
    assert applied["sizing"]["target_risk_dollars"] == base["sizing"]["target_risk_dollars"]
    assert applied["exits"]["time_stop"]["exit_time"] == base["exits"]["time_stop"]["exit_time"]


def test_study_suffix_isolates_both_arms_and_preserves_default():
    storage = optuna.storages.InMemoryStorage()
    common = dict(feed="sip", cost_stress="conservative", dataset_hash="dataset", config_hash="cfg")
    a = OptunaStudy(**common, storage_uri=storage, study_name_suffix="baseline30").create()
    b = OptunaStudy(**common, storage_uri=storage, study_name_suffix="reduced28").create()
    a.optimize(lambda t: t.suggest_float("x", 0, 1), n_trials=1)
    assert a.study_name != b.study_name and len(b.trials) == 0
    assert not build_study_name(feed="sip", cost_stress="conservative", dataset_hash="dataset").endswith("__")
    with pytest.raises(ValueError):
        build_study_name(feed="sip", cost_stress="conservative", dataset_hash="dataset", suffix="../bad")


@pytest.mark.parametrize("risk_dollars", [50, 200, 960.0976463800389, 1000])
@pytest.mark.parametrize("bankroll", [None, 45000.0, 180000.0])
def test_target_risk_has_no_effect_on_equal_slice_notional(risk_dollars, bankroll):
    cfg = load_config(LAB / "configs/_fastrealism_study.yml")["sizing"]
    expected = compute_target_notional(cfg, bankroll)
    cfg["target_risk_dollars"] = risk_dollars
    assert compute_target_notional(cfg, bankroll) == expected


@pytest.mark.parametrize("walker", [_walk_lot_exit_numpy, _walk_lot_exit_pandas])
@pytest.mark.parametrize("clock", ["15:15", "15:30", "15:45", "15:55"])
def test_intraday_time_stop_does_not_close_fast_realism_position(walker, clock):
    bars = _quiet_path_to("15:59")
    cfg = {"time_stop": {"enabled": True, "exit_time": clock}}
    # Bounded live-style polling prevents the fixture's end-of-path fallback.
    ev = walker(_lot(), bars, exit_cfg=cfg, simulation_mode="fast_realism",
                until_ts=pd.Timestamp("2024-09-04 15:59", tz="America/New_York").tz_convert("UTC"))
    assert ev is None
    # Positive control: the same path actually exercises the time-stop branch.
    ev = walker(_lot(), bars, exit_cfg=cfg, simulation_mode="smoke_fixture")
    assert ev is not None and ev.exit_reason == "time_stop"


def test_comparison_rejects_different_datasets():
    a = {"study_name": "a", "study_metadata": {"dataset_hash": "one"}}
    b = {"study_name": "b", "study_metadata": {"dataset_hash": "two"}}
    with pytest.raises(RuntimeError, match="dataset_hash"):
        experiment.verify_pair({"baseline30": a, "reduced28": b})


@pytest.mark.parametrize("fail_readiness", [False, True])
def test_pair_orchestration_and_fail_closed_preflight(tmp_path, monkeypatch, fail_readiness):
    import sqlalchemy
    from bowaka_v2_lab.optuna import autoconfig
    base = load_config(LAB / "configs/_fastrealism_study.yml")
    base.pop("_source_path")
    base["backtest"].update(start_date="2024-08-16", end_date="2026-10-16")
    source = tmp_path / "resolved.yml"
    source.write_text(yaml.safe_dump(base))
    monkeypatch.setattr(experiment, "LAB", tmp_path / "bowaka_v2_lab")
    monkeypatch.setattr(experiment, "REPO", tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(autoconfig, "resolve_walkforward_config", lambda *a, **k: SimpleNamespace(path=source))
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, *args): pass
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=Connection, dispose=lambda: None)
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *a, **k: engine)
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        if "--config" in command:
            if fail_readiness:
                raise experiment.subprocess.CalledProcessError(1, command)
            return
        config = Path(command[command.index("CONFIG_PATH") + 1])
        cfg = yaml.safe_load(config.read_text())
        arm = config.parent.name
        dest = config.parent / "optuna"
        dest.mkdir()
        name = "bowaka_v2_sip_walkforward_conservative_data_20261024__" + cfg["optuna"]["study_name_suffix"]
        summary = dict(status="ok", study_name=name, n_trials_requested=2, n_trials_completed=2,
                       n_startup_trials=1, feed="sip", simulation_mode="fast_realism", best_value=0.1,
                       study_metadata=dict(dataset_hash="same", code_hash="same", fold_definitions=[1],
                                           holdout_definition=[2], seed=1337))
        (dest / (name + ".json")).write_text(json.dumps(summary))
    monkeypatch.setattr(experiment.subprocess, "run", execute)
    if fail_readiness:
        with pytest.raises(experiment.subprocess.CalledProcessError):
            experiment.run("test", 2, 1, 1)
        assert len(calls) == 1  # no notebook launched
        manifest = experiment.LAB / "artifacts/dimension_pruning/test/experiment.json"
        assert json.loads(manifest.read_text())["status"] == "failed"
    else:
        manifest = experiment.run("test", 2, 1, 1)
        doc = json.loads(manifest.read_text())
        assert doc["status"] == "complete" and doc["comparable"]
        assert len(calls) == 4  # two readiness gates before two sequential notebooks
        assert all("--config" in cmd for cmd in calls[:2])
        with pytest.raises(FileExistsError):
            experiment.run("test", 2, 1, 1)


def test_guard_detects_experiment_between_notebooks(monkeypatch):
    guard_spec = importlib.util.spec_from_file_location("pruning_guard", LAB.parents[1] / "scripts/check_study_active.py")
    guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(guard)
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout="RSS COMMAND\n 10000 python scripts/run_dimension_pruning_experiment.py --run-id test\n"))
    assert guard.main() == 0
