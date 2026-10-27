"""Shared preparation must preserve complete fixed-parameter replay outputs."""
import datetime as dt
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from bowaka_v2_lab.devtools.wf_lake import build_tiny_lake
from bowaka_v2_lab.optuna import fold_context as fc
from bowaka_v2_lab.optuna.holdout_guard import HoldoutGuard
from bowaka_v2_lab.optuna.shared_preparation import save_preparation
from bowaka_v2_lab.optuna.walkforward import build_walkforward_splits
from bowaka_v2_lab.optuna.walkforward_runner import _run_fold_backtest_objective
from tests.integration.test_fold_context_parity import _paths


def test_shared_preparation_roundtrip_and_replay(tmp_path, monkeypatch):
    lake = tmp_path / "lake"
    start, end = dt.date(2024, 1, 1), dt.date(2024, 5, 1)
    build_tiny_lake(lake, ["BBB", "AAA"], start=start, end=end)
    plan = build_walkforward_splits(full_start=start, full_end=end, train_months=1,
                                   val_months=1, final_holdout_months=1)
    cfg = {"market_data": {"feed": "iex", "shared_root": str(lake)},
           "simulation": {"mode": "smoke_fixture"}, "backtest": {"start_date": str(start), "end_date": str(end)},
           "universe": {"symbols": ["BBB", "AAA"]}, "session": {"scan_interval_seconds": 1800},
           "optuna": {"acceleration": {"startup_dq_cache": {"enabled": True}, "batch_daily_cache": {"enabled": True}}},
           "strategy_version": "0.1.0"}
    kwargs = dict(lake_root=lake, feed="iex", symbols=["BBB", "AAA"], paths=_paths(tmp_path),
                  holdout_guard=HoldoutGuard(plan.final_holdout_start, plan.final_holdout_end), cached_suppliers=True)
    original = fc.build_fold_contexts(cfg, plan, **kwargs)
    original_holdout = fc.build_holdout_context(cfg, plan, **kwargs)
    root = tmp_path / "prepared"
    for ctx in (*original, original_holdout):
        save_preparation(ctx, cfg, root)
    def forbidden(*args, **kwargs):
        raise AssertionError("worker must not rebuild shared preparation")
    monkeypatch.setattr(fc, "build_pit_universe_for_sessions", forbidden)
    from bowaka_v2_lab.data import daily_cache_batch, data_quality
    monkeypatch.setattr(daily_cache_batch, "build_daily_cache_for_sessions_from_lake", forbidden)
    monkeypatch.setattr(data_quality, "build_data_quality_report", forbidden)
    loaded = fc.build_fold_contexts(cfg, plan, preparation_cache_root=str(root), **kwargs)
    for before, after in zip(original, loaded):
        assert before.sessions == after.sessions
        assert before.universe_by_session == after.universe_by_session
        assert before.eligible_symbols_by_session == after.eligible_symbols_by_session
        assert before.startup_dq_report == after.startup_dq_report
        for day in before.sessions:
            pd.testing.assert_frame_equal(before.daily_cache_by_session[day], after.daily_cache_by_session[day], check_exact=True)
    # Restore the DQ function for trial-dependent work; only preparation was mocked.
    monkeypatch.undo()
    # The separate warm-loop benchmark supplies the same checked preparation to
    # both implementations, then restores every hook before timing any trial.
    script = Path(__file__).resolve().parents[2] / "scripts" / "validate_performance_release.py"
    spec = importlib.util.spec_from_file_location("release_harness", script)
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    monkeypatch.setattr(harness, "resolved_config", lambda args: cfg)
    fixture_plan = replace(plan, splits=(plan.splits[0],))
    fixture_args = SimpleNamespace(fold_index=0, shared=False, prepared_fixture=root)
    originals = (fc.build_pit_universe_for_sessions,
                 daily_cache_batch.build_daily_cache_for_sessions_from_lake,
                 data_quality.build_data_quality_report)
    restore = harness._install_preparation_fixture(fixture_args, cfg, fixture_plan, lake, kwargs["symbols"])
    try:
        fixture_ctx = fc.build_fold_contexts(cfg, fixture_plan, **kwargs)[0]
        assert fixture_ctx.universe_by_session == original[0].universe_by_session
        assert fixture_ctx.startup_dq_report == original[0].startup_dq_report
        for day in fixture_ctx.sessions:
            pd.testing.assert_frame_equal(fixture_ctx.daily_cache_by_session[day],
                                          original[0].daily_cache_by_session[day], check_exact=True)
    finally:
        restore()
    assert originals == (fc.build_pit_universe_for_sessions,
                         daily_cache_batch.build_daily_cache_for_sessions_from_lake,
                         data_quality.build_data_quality_report)
    fixture_args.fold_index = None
    restore = harness._install_preparation_fixture(fixture_args, cfg, plan, lake, kwargs["symbols"])
    try:
        full = (*fc.build_fold_contexts(cfg, plan, **kwargs), fc.build_holdout_context(cfg, plan, **kwargs))
        for expected, actual in zip((*original, original_holdout), full):
            assert actual.universe_by_session == expected.universe_by_session
            assert actual.startup_dq_report == expected.startup_dq_report
            for day in actual.sessions:
                pd.testing.assert_frame_equal(actual.daily_cache_by_session[day],
                                              expected.daily_cache_by_session[day], check_exact=True)
    finally:
        restore()
    before, after = original[0], loaded[0]
    run_kwargs = {k: kwargs[k] for k in ("lake_root", "feed", "symbols", "paths")}
    run_kwargs.update(val_start=before.val_start, val_end=before.val_end)
    a = _run_fold_backtest_objective(cfg, ctx=before, **run_kwargs)
    b = _run_fold_backtest_objective(cfg, ctx=after, **run_kwargs)
    assert a.trades == b.trades
    assert a.daily_equity == b.daily_equity
    assert a.summary == b.summary
    changed = dict(cfg, strategy_version="changed")
    with pytest.raises(ValueError, match="identity"):
        fc.build_fold_contexts(changed, plan, preparation_cache_root=str(root), **kwargs)
    with pytest.raises(ValueError, match="identity"):
        fc.build_fold_contexts(cfg, plan, preparation_cache_root=str(root),
                               **dict(kwargs, symbols=["NARROWED"]))
    data = root / before.fold_id / f"daily_{before.sessions[0]}.parquet"
    data.write_bytes(b"injected corruption")
    with pytest.raises(ValueError, match="Corrupt"):
        fc.build_fold_contexts(cfg, plan, preparation_cache_root=str(root), **kwargs)
