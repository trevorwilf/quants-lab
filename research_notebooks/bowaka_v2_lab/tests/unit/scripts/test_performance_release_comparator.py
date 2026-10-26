import importlib.util
from pathlib import Path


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
