import importlib.util
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _module(name):
    path = Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_replay_comparison_preserves_decisions_ids_quantities_and_order():
    module = _module("compare_performance_replay")
    original = {"trades": [{"position_id": "a", "qty": 2, "price": 1.0},
                           {"position_id": "b", "qty": 3, "price": 2.0}]}
    assert not module.differences(original, original)
    assert module.differences(original, {"trades": list(reversed(original["trades"]))})
    assert module.differences({"orders": [{"qty": 1.0}]}, {"orders": [{"qty": 1.0 + 1e-12}]}, feature_tolerance=1e-10)
    assert module.differences({"decisions": [{"decision": "accepted"}]}, {"decisions": [{"decision": "rejected"}]})


def test_feature_tolerance_does_not_relax_gate_or_rank_equality():
    module = _module("compare_performance_replay")
    def event(value):
        return {"candidate_events": [{"features": {"gap_pct": value}, "candidate_rank": 1,
                                     "gate_results": {"gap": True}}]}
    a, b = event(1.0), event(1.0 + 1e-12)
    assert module.differences(a, b)
    assert not module.differences(a, b, feature_tolerance=1e-10)
    b["candidate_events"][0]["gate_results"]["gap"] = False
    assert module.differences(a, b, feature_tolerance=1e-10)


def test_canonicalization_only_excludes_forensic_fingerprints():
    module = _module("validate_performance_release")
    assert module._canonical({"run_id": "volatile", "config_hash": "changed", "trades": [
        {"position_id": "a", "qty": 3, "price": 1.5, "scan_timestamp": "stable"}]}) == {
        "trades": [{"position_id": "a", "qty": 3, "price": 1.5, "scan_timestamp": "stable"}]}


def test_prepared_symbols_preserve_full_uncapped_union_and_reject_corruption(tmp_path, monkeypatch):
    module = _module("validate_performance_release")
    first, holdout, end = (dt.date(2024, 1, day) for day in (2, 3, 4))
    plan = SimpleNamespace(splits=[SimpleNamespace(val_start=first, val_end=holdout)],
                           final_holdout_start=holdout, final_holdout_end=end)
    cfg = {"simulation": {"mode": "intended_realism"}}
    for name, day, symbols in ((f"f0_{first}", first, ["Z", "A"]),
                               (f"holdout_{holdout}", holdout, ["B", "Z"])):
        payload = {"universe": [[str(day), [[s, {"eligible_for_bowaka_equity_bucket": True}]
                                          for s in symbols] + [["REJECTED", {"eligible_for_bowaka_equity_bucket": False}]]]]}
        path = tmp_path / name / "inputs.json"
        module.write_json(path, payload)
        module.write_json(path.parent / "manifest.json", {"schema_version": 1,
            "checksums": {"inputs.json": hashlib.sha256(path.read_bytes()).hexdigest()}})
    assert module._prepared_symbols(cfg, plan, tmp_path) == ["A", "B", "Z"]
    path.write_text("{}")
    with pytest.raises(ValueError, match="Corrupt"):
        module._prepared_symbols(cfg, plan, tmp_path)
    from bowaka_v2_lab.optuna import walkforward_runner
    monkeypatch.setattr(walkforward_runner, "_resolve_symbols", lambda *args, **kwargs: ["ORIGINAL_PROBE"])
    assert module._prepared_symbols({"simulation": {"mode": "fast_realism"}}, plan, tmp_path) == ["ORIGINAL_PROBE"]


def test_release_artifact_isolation_is_checked_before_preparation(tmp_path, monkeypatch):
    module = _module("validate_performance_release")
    import bowaka_v2_lab.config as config
    lab = tmp_path / "bowaka_v2_lab"
    original = {"paths": {"lab_root": str(lab), "data_root": str(lab / "data"),
                           "artifact_root": str(lab / "original_artifacts")},
                "optuna": {"acceleration": {"scan_matrix": {}}}}
    monkeypatch.setattr(config, "load_config", lambda path: copy.deepcopy(original))
    args = SimpleNamespace(experiment=tmp_path, out=tmp_path / "temporary", variant="off", matrix_root=None)
    cfg = module.resolved_config(args)
    assert Path(cfg["paths"]["artifact_root"]) == args.out / "bowaka_v2_lab" / "artifacts"
    assert cfg["optuna"]["acceleration"]["scan_matrix"]["max_cached_sessions"] == 32
    args.matrix_cache_sessions = 0
    assert module.resolved_config(args)["optuna"]["acceleration"]["scan_matrix"]["max_cached_sessions"] == 0
    original["paths"]["data_root"] = str(tmp_path / "wrong_strategy")
    with pytest.raises(ValueError, match="data_root"):
        module.resolved_config(args)
