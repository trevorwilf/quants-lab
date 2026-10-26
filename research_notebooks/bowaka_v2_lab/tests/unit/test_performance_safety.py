"""Regression gates for result-preserving performance changes."""
import copy
import datetime as dt
import json
import hashlib

import numpy as np
import pandas as pd
import pytest

from bowaka_v2_lab.data.lineage import data_identity_hash
from bowaka_v2_lab.scanner import scan_matrix as sm
from bowaka_v2_lab.scanner.scan_context import build_scan_session_context
from bowaka_v2_lab.utils.checkpoints import FinalistCheckpoint
from tests.unit.test_dimension_pruning_experiment import experiment


def test_data_identity_excludes_only_code_and_config():
    components = dict(manifest_canonical="{}", parquet_partition_paths=["a"],
                      parquet_footer_hashes={"a": "123"}, asset_snapshot_id="a",
                      adjustment_policy="raw", config_hash="a", code_manifest_hash="a")
    expected = data_identity_hash(components)
    assert data_identity_hash(dict(components, config_hash="b", code_manifest_hash="b")) == expected
    for key in ("manifest_canonical", "parquet_partition_paths", "parquet_footer_hashes",
                "asset_snapshot_id", "adjustment_policy"):
        assert data_identity_hash(dict(components, **{key: "changed"})) != expected
    with pytest.raises(ValueError):
        data_identity_hash({})


def _result(name, dataset):
    return dict(study_name=name, best_value=1.0, feed="sip", simulation_mode="fast_realism",
                n_trials_requested=2, n_trials_completed=2, n_startup_trials=1,
                study_metadata=dict(dataset_hash=dataset, code_hash="same", fold_definitions=[1],
                                    holdout_definition=[2], seed=1337,
                                    data_identity_hash="data", data_identity_schema_version=1))


def test_comparison_accepts_intentional_config_difference_but_preserves_lineage():
    arms = {"baseline30": _result("a", "config-a"), "reduced28": _result("b", "config-b")}
    before = copy.deepcopy(arms)
    assert experiment.verify_pair(arms)["dataset_hashes"] == {
        "baseline30": "config-a", "reduced28": "config-b"}
    assert arms == before
    for key in ("data_identity_hash", "code_hash", "seed", "fold_definitions", "holdout_definition"):
        changed = copy.deepcopy(arms)
        changed["reduced28"]["study_metadata"][key] = "changed"
        with pytest.raises(RuntimeError):
            experiment.verify_pair(changed)


def test_checkpoint_resume_integrity_and_identity(tmp_path):
    path = tmp_path / "checkpoint"
    candidate = {"number": 5, "params": {"x": 0.3}}
    result = {"number": 5, "score": 0.7}
    cp = FinalistCheckpoint(path, {"data": "d", "code": "c"})
    assert cp.load(candidate) is None
    cp.save(candidate, result)
    with pytest.raises(FileExistsError):
        FinalistCheckpoint(path, {"data": "d", "code": "c"})
    cp = FinalistCheckpoint(path, {"data": "d", "code": "c"}, resume=True)
    assert cp.load(candidate) == result
    with pytest.raises(ValueError):
        FinalistCheckpoint(path, {"data": "changed", "code": "c"}, resume=True)
    with pytest.raises(ValueError):
        cp.load({"number": 5, "params": {"x": 0.4}})
    p = path / "trial_5.json"
    raw = json.loads(p.read_text())
    raw["result"]["score"] = 99
    p.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="Corrupt"):
        cp.load(candidate)
    assert not list(path.glob("*.tmp"))


def test_checkpoint_resume_preserves_tie_completion_order(tmp_path):
    a, b = {"number": 7}, {"number": 2}
    checkpoint = FinalistCheckpoint(tmp_path / "cp", {"input": "same"})
    checkpoint.save(a, dict(a, combined_score=0.5))
    checkpoint.save(b, dict(b, combined_score=0.5))
    resumed = FinalistCheckpoint(tmp_path / "cp", {"input": "same"}, resume=True)
    loaded = [resumed.load(b), resumed.load(a)]
    assert [r["number"] for r in resumed.in_completion_order(loaded)] == [7, 2]


def _saved_comparison(tmp_path, monkeypatch):
    from bowaka_v2_lab.data import lineage
    source = tmp_path / "original" / "research_notebooks" / "a.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"# original bytes\n")
    root = tmp_path / "experiment"
    root.mkdir()
    manifest = {"run_id": "test", "status": "failed", "trials_per_arm": 2,
                "source_sha256": {"/quants-lab/research_notebooks/a.py": hashlib.sha256(source.read_bytes()).hexdigest()},
                "arms": {a: {"status": "complete"} for a in ("baseline30", "reduced28")}}
    (root / "experiment.json").write_text(json.dumps(manifest))
    components = dict(manifest_canonical="{}", parquet_partition_paths=["a"],
                      parquet_footer_hashes={"a": "123"}, asset_snapshot_id="a",
                      adjustment_policy="raw", config_hash="unused", code_manifest_hash="same")
    for arm in ("baseline30", "reduced28"):
        folder = root / arm / "optuna"
        folder.mkdir(parents=True)
        result = _result(arm, lineage._sha256_of_obj(dict(components, config_hash=arm)))
        result["status"] = "ok"
        result["study_metadata"]["lab_config_hash"] = arm
        result["study_metadata"].pop("data_identity_hash")
        result["study_metadata"].pop("data_identity_schema_version")
        (folder / f"study__prune2_test_{arm}.json").write_text(json.dumps(result))
    monkeypatch.setattr(lineage, "content_addressed_dataset_hash", lambda **kw: {"components": components})
    return root, source, components


def test_recovery_preserves_originals_and_refuses_overwrite(tmp_path, monkeypatch):
    root, source, _ = _saved_comparison(tmp_path, monkeypatch)
    originals = {p: p.read_bytes() for p in root.rglob("*.json")}
    out = experiment.recover_comparison(root, lake_root=tmp_path, source_snapshot=source.parents[1])
    assert json.loads(out.read_text())["comparable"]
    assert all(p.read_bytes() == data for p, data in originals.items())
    with pytest.raises(FileExistsError):
        experiment.recover_comparison(root, lake_root=tmp_path, source_snapshot=source.parents[1])


@pytest.mark.parametrize("changed", ["source", "lake", "active"])
def test_recovery_refuses_unproven_identity_or_active_run(tmp_path, monkeypatch, changed):
    root, source, components = _saved_comparison(tmp_path, monkeypatch)
    if changed == "source":
        source.write_bytes(b"# changed\n")
    elif changed == "lake":
        components["asset_snapshot_id"] = "changed"
    else:
        path = root / "experiment.json"
        manifest = json.loads(path.read_text())
        manifest["status"] = "running"
        path.write_text(json.dumps(manifest))
    with pytest.raises(RuntimeError):
        experiment.recover_comparison(root, lake_root=tmp_path, source_snapshot=source.parents[1])
    assert not (root / "comparison_recovered.json").exists()


def _matrix(root, dates):
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps({"sessions": [d.isoformat() for d in dates]}))
    for day in dates:
        part = root / f"session={day}"
        part.mkdir()
        np.save(part / "scan_timestamps_ns.int64.npy", np.array([1], dtype="int64"))
        np.save(part / "symbol_ids.int32.npy", np.array([0], dtype="int32"))
        for prefix, columns, dtype, shape in (
            ("dyn_f64", sm.DYNAMIC_FLOAT64_COLUMNS, "float64", (1, 1)),
            ("dyn_i64", sm.DYNAMIC_INT64_COLUMNS, "int64", (1, 1)),
            ("dyn_u8", sm.DYNAMIC_UINT8_COLUMNS, "uint8", (1, 1)),
            ("stat_f64", sm.STATIC_FLOAT64_COLUMNS, "float64", (1,)),
            ("stat_i8", sm.STATIC_INT8_COLUMNS, "int8", (1,)),
        ):
            for col in columns:
                np.save(part / f"{prefix}__{col}.npy", np.ones(shape, dtype=dtype))
        pd.DataFrame({"symbol": ["AAA"], "symbol_id": [0]}).to_parquet(part / "universe_meta.parquet")


def test_matrix_cache_bounded_readonly_and_guarded(tmp_path, monkeypatch):
    a, b = dt.date(2024, 1, 2), dt.date(2024, 1, 3)
    root = tmp_path / "matrix"
    _matrix(root, [a, b])
    store = sm.ScanMatrixStore(root, max_cached_sessions=1, holdout_window=(a, b))
    first = store.open_session(a, purpose="final_holdout")
    assert store.open_session(a, purpose="final_holdout") is first
    with pytest.raises(sm.HoldoutMatrixReadError):
        store.open_session(a, purpose="objective")
    with pytest.raises(ValueError):
        first.dynamic_float64["last_price"][0, 0] = 100
    store.open_session(b)
    assert len(store._session_cache) == 1
    assert first.dynamic_float64["last_price"][0, 0] == 1  # eviction does not close live views
    assert store.open_session(a, purpose="final_holdout") is not first
    tiny = sm.ScanMatrixStore(root, max_cached_bytes=1)
    tiny.open_session(b)
    assert not tiny._session_cache
    (root / "manifest.json").write_text('{"sessions": [], "changed": true}')
    with pytest.raises(sm.MatrixVerifyError, match="changed"):
        store.open_session(a, purpose="final_holdout")


def test_scan_metadata_reused_but_trial_memos_and_hash_are_fresh(monkeypatch):
    cfg = {"signals": {"price_min": 1}}
    frame = pd.DataFrame([{"symbol": "AAA", "avg_dollar_volume_20d": 100_000.0}])
    universe = {"symbols": [{"symbol": "AAA"}]}
    times = [pd.Timestamp("2024-01-02 15:00", tz="UTC")]
    base = build_scan_session_context(cfg, frame, universe, times)
    changed = {"signals": {"price_min": 2}}
    fresh = build_scan_session_context(changed, frame, universe, times)
    reused = build_scan_session_context(changed, frame, universe, times, precomputed=base)
    assert reused.cache_by_sym is base.cache_by_sym
    assert reused.config_hash_v == fresh.config_hash_v != base.config_hash_v
    assert reused.volume_curve_fraction_by_scan_bucket == fresh.volume_curve_fraction_by_scan_bucket
    reused._matrix_baseline_cache[False] = "trial-local"
    assert not base._matrix_baseline_cache
    with pytest.raises(TypeError):
        reused.cache_by_sym["AAA"]["avg_dollar_volume_20d"] = 0
    other = build_scan_session_context({"historical_features": {"volume_curve": {"fallback_opening_15m_share": 0.2}}},
                                      frame, universe, times, precomputed=base)
    assert other.cache_by_sym is not base.cache_by_sym


def test_benchmark_does_not_divide_parallel_throughput_twice(capsys):
    from tests.unit.scripts.test_benchmark_walkforward_trial_smoke import _load_module
    mod = _load_module()
    mod._print_metrics(dict(label="test", config="test", status="ok", n_trials_completed=16,
                           wall_seconds=160, per_trial_seconds=10, n_jobs=16,
                           scanner_symbols_seen=0, matrix_scans_evaluated=20), target_trials=360)
    assert "1.0h (60 min wall-clock)" in capsys.readouterr().out


@pytest.mark.parametrize("unit", ["ns", "us", "ms"])
def test_indexed_supplier_matches_masking_at_boundaries(tmp_path, monkeypatch, unit):
    from bowaka_common.marketdata import MarketDataStore
    from bowaka_v2_lab.data.cached_suppliers import CachedSessionMarketData
    adapter = CachedSessionMarketData(MarketDataStore(tmp_path))
    times = pd.DatetimeIndex(["2024-01-02 14:30Z", "2024-01-02 14:31Z", "2024-01-02 14:32Z", None]).as_unit(unit)
    frame = pd.DataFrame({"timestamp": times, "close": [1., 2., 3., 4.]})
    monkeypatch.setattr(adapter, "_minute_month", lambda *args: frame)
    for lo in pd.date_range("2024-01-02 14:29:30Z", periods=8, freq="30s"):
        for hi in (lo, lo + pd.Timedelta(seconds=90)):
            expected = frame[(frame.timestamp >= lo) & (frame.timestamp <= hi)].sort_values("timestamp").reset_index(drop=True)
            actual = adapter._range("AAA", lo, hi)
            pd.testing.assert_frame_equal(actual, expected)
    actual.iloc[0:0]  # caller frames are independent of the cache
    assert frame.close.tolist() == [1., 2., 3., 4.]


def test_full_matrix_comparator_finds_interior_drift_and_missing_value_changes(tmp_path):
    from bowaka_v2_lab.scanner.matrix_fidelity import compare_matrix_stores
    day = dt.date(2024, 1, 2)
    a, b = tmp_path / "a", tmp_path / "b"
    _matrix(a, [day])
    _matrix(b, [day])
    assert compare_matrix_stores(a, b)["status"] == "ok"
    name = f"session={day}/dyn_f64__last_price.npy"
    np.save(b / name, np.array([[2.]], dtype=np.float64))
    report = compare_matrix_stores(a, b)
    assert report["status"] == "fail" and report["issues"][0]["column"] == "dyn_f64__last_price.npy"
    np.save(b / name, np.array([[np.nan]], dtype=np.float64))
    assert compare_matrix_stores(a, b)["status"] == "fail"


def test_matrix_comparator_rejects_identically_incomplete_stores(tmp_path):
    from bowaka_v2_lab.scanner.matrix_fidelity import compare_matrix_stores
    day = dt.date(2024, 1, 2)
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        _matrix(root, [day])
        (root / f"session={day}/dyn_f64__last_price.npy").unlink()
    report = compare_matrix_stores(a, b)
    assert report["status"] == "fail"
    assert report["issues"][0]["kind"] == "column_set"
