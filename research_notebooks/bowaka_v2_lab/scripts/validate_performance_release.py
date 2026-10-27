"""Offline release evidence: fixed historical inputs, never an optimization search.

Run each variant in a fresh process with the desired source tree on PYTHONPATH.
The lake and original matrices should be mounted read-only. Outputs are exclusive
to --out; no production configuration, study, data or cache is overwritten.
"""
from __future__ import annotations

import argparse
import copy
from dataclasses import asdict, replace
import datetime as dt
import hashlib
import json
import logging
import os
from pathlib import Path
import resource
import time

import yaml

_PARTITION_BUILD = None
_KERNEL_BUILD = None
_KERNEL_CALLS = 0
_TIMING_ROOT = None


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, default=str)


def _count_kernel(*args, **kwargs):
    global _KERNEL_CALLS
    _KERNEL_CALLS += 1
    return _KERNEL_BUILD(*args, **kwargs)


def _timed_partition(day, cfg, lake_root, feed, **kwargs):
    global _KERNEL_CALLS
    _KERNEL_CALLS = 0
    start = time.perf_counter()
    result = _PARTITION_BUILD(day, cfg, lake_root, feed, **kwargs)
    timing = dict(session=str(day), scope=kwargs["scope"], seconds=time.perf_counter() - start,
                  numba_calls=_KERNEL_CALLS,
                  nopython_signatures=len(_KERNEL_BUILD.nopython_signatures) if _KERNEL_BUILD else 0,
                  symbols=result["n_symbols"], scans=result["n_scans"])
    write_json(_TIMING_ROOT / kwargs["scope"] / f"{day}.json", timing)
    print(json.dumps({"partition_complete": timing}), flush=True)
    return result


def resolved_config(args):
    from bowaka_v2_lab.config import BowakaV2Paths, load_config
    cfg = load_config(args.experiment / "reduced28" / "config.yml")
    cfg.pop("_source_path", None)
    cfg["paths"]["artifact_root"] = str(args.out / "bowaka_v2_lab" / "artifacts")
    # Never connect to the production Optuna database, even if extended later.
    cfg["optuna"]["storage"] = "sqlite:///:memory:"
    accel = cfg["optuna"].setdefault("acceleration", {})
    accel["numba"] = {"enabled": args.variant == "numba"}
    accel["shared_fold_preparation"] = {"enabled": args.variant != "baseline"}
    accel["scan_matrix"]["max_cached_sessions"] = getattr(args, "matrix_cache_sessions", 32)
    accel["scan_matrix"]["max_cached_bytes"] = 2 * 1024**3
    if args.variant != "baseline":
        accel["scan_matrix"]["store_root"] = str(args.out / "matrices" / "validation")
    if args.matrix_root:
        accel["scan_matrix"]["store_root"] = str(args.matrix_root)
    # Fail before any expensive preparation if an output path is inadmissible.
    BowakaV2Paths.from_config(cfg, repo_root=Path(__file__).resolve().parents[3]).assert_strategy_isolation()
    # Select both arm winners without consulting new holdout outcomes.
    # Frozen parameters absent from reduced28 remain their original config values.
    return cfg


def matrix(args):
    global _PARTITION_BUILD, _KERNEL_BUILD, _TIMING_ROOT
    from bowaka_v2_lab.scanner import scan_matrix as sm
    cfg = resolved_config(args)
    if args.variant == "baseline":
        raise ValueError("Baseline uses the original read-only matrices")
    args.out.mkdir(parents=True, exist_ok=False)
    config = args.out / "resolved.yml"
    with config.open("x", encoding="utf-8") as handle:
        yaml.safe_dump(cfg, handle, sort_keys=False)
    _PARTITION_BUILD = sm.build_session_partition
    sm.build_session_partition = _timed_partition
    _TIMING_ROOT = args.out / "partition_timings"
    if args.variant == "numba":
        import numba
        from bowaka_v2_lab.features import _numba_scan_features as kernels
        if not kernels._NUMBA_AVAILABLE or numba.config.DISABLE_JIT:
            raise RuntimeError("Compiled Numba is required; fallback is not a valid release test")
        _KERNEL_BUILD = kernels.build_session_columns_nb
        kernels.build_session_columns_nb = _count_kernel
    all_timings = []
    for scope in ("validation", "holdout"):
        root = sm.resolve_scan_matrix_store_root(cfg["optuna"]["acceleration"]["scan_matrix"], scope)
        start = time.perf_counter()
        sm.build_scan_matrix(config, scope=scope, workers=args.workers,
                             max_optuna_workers=args.workers, reserve_gib=32, store_root=root)
        build_seconds = time.perf_counter() - start
        report = sm.verify_scan_matrix(root, config, sample_count=10000, strict=True, vectorized_check=True)
        if report["status"] != "ok" or not report["sampled"]:
            raise RuntimeError("Matrix verification must pass with nonempty coverage")
        write_json(root / "parity_proof.json", {
            "matrix_id": report["matrix_id"], "config_input_hash": report["config_input_hash"],
            "dataset_hash": report["dataset_hash"], "verifier_version": 2,
            "verified_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "sampled": report["sampled"],
        })
        write_json(args.out / f"verify_{scope}.json", report)
        all_timings.append({"scope": scope, "build_seconds": build_seconds,
                            "sessions": report["session_count"]})
    parts = [json.loads(p.read_text()) for p in _TIMING_ROOT.glob("*/*.json")]
    calls = sum(p["numba_calls"] for p in parts)
    if args.variant == "numba" and (calls == 0 or not any(p["nopython_signatures"] for p in parts)):
        raise RuntimeError("Numba matrix test did not execute a compiled kernel")
    write_json(args.out / "matrix_summary.json", {"status": "ok", "variant": args.variant,
               "timings": all_timings, "numba_calls": calls, "partitions": len(parts),
               "peak_parent_rss_gib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024**2})


def _canonical(value):
    """Drop only forensic config/run fingerprints, never trading IDs or values.

    UUID4 generation is seeded in replay, preserving relationships and order.
    Scanner config_hash necessarily differs with matrix path/backend settings.
    """
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items() if k not in {"config_hash", "run_id"}}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value


def _prepared_symbols(cfg, plan, root):
    """Preserve the original mode's preflight symbols for a warm replay.

    Intended-realism's full PIT union comes from verified preparation metadata;
    other modes retain their original inexpensive lake-symbol probe. The selected
    fold's load_preparation checks the exact list against its original identity.
    No coverage or freshness gate is waived or changed.
    """
    explicit = (cfg.get("universe") or {}).get("symbols")
    if explicit:
        return [str(s) for s in explicit]
    preflight = (cfg.get("optuna") or {}).get("preflight") or {}
    if (cfg["simulation"]["mode"] != "intended_realism"
            or preflight.get("research_waiver_capped_symbols")):
        from bowaka_v2_lab.optuna.walkforward_runner import _resolve_symbols
        return _resolve_symbols(cfg, cfg.get("market_data") or {},
                                sim_mode=cfg["simulation"]["mode"], plan=plan)
    from bowaka_v2_lab.optuna.calendar_sessions import calendar_sessions_half_open
    windows = [(f"f{i}_{s.val_start}", s.val_start, s.val_end) for i, s in enumerate(plan.splits)]
    windows.append((f"holdout_{plan.final_holdout_start}", plan.final_holdout_start, plan.final_holdout_end))
    union = set()
    for fold_id, first, last in windows:
        folder = Path(root) / fold_id
        manifest = json.loads((folder / "manifest.json").read_text())
        raw = (folder / "inputs.json").read_bytes()
        if (manifest.get("schema_version") != 1 or hashlib.sha256(raw).hexdigest()
                != manifest.get("checksums", {}).get("inputs.json")):
            raise ValueError("Corrupt prepared symbol metadata")
        universe = json.loads(raw)["universe"]
        expected = [str(s) for s in calendar_sessions_half_open(first, last)]
        if [day for day, _records in universe] != expected:
            raise ValueError("Prepared symbol metadata does not cover the full window")
        union.update(symbol for _day, records in universe for symbol, record in records
                     if record["eligible_for_bowaka_equity_bucket"])
    if not union:
        raise ValueError("Prepared PIT union is empty; cannot use a vacuous benchmark")
    return sorted(union)


def replay(args):
    import random
    import uuid
    from bowaka_v2_lab.config import BowakaV2Paths
    from bowaka_v2_lab.data.lineage import resolve_lake_root
    from bowaka_v2_lab.optuna import walkforward_runner as wr
    from bowaka_v2_lab.optuna.fold_context import build_fold_contexts, build_holdout_context
    from bowaka_v2_lab.optuna.holdout_guard import HoldoutGuard
    from bowaka_v2_lab.optuna.walkforward import build_walkforward_splits
    from bowaka_v2_lab.optuna.objective import compute_objective, fold_result_from_backtest_result
    from bowaka_v2_lab.utils.profile_counters import profile_counters_context, set_counters_enabled
    cfg = resolved_config(args)
    replay_root = args.out / ("replay_shared" if args.shared else "replay")
    replay_root.mkdir(parents=True, exist_ok=False)
    wf = cfg["optuna"]["walkforward"]
    plan = build_walkforward_splits(full_start=wr._to_date(cfg["backtest"]["start_date"]),
        full_end=wr._to_date(cfg["backtest"]["end_date"]), train_months=wf["train_months"],
        val_months=wf["val_months"], final_holdout_months=wf["final_holdout_months"],
        step_months=wf.get("step_months"))
    lake = resolve_lake_root(cfg)
    symbol_started = time.perf_counter()
    prepared_root = args.prepared_fixture or (args.out / "shared_inputs" if args.shared else None)
    symbols = (_prepared_symbols(cfg, plan, prepared_root) if prepared_root else
               wr._resolve_symbols(cfg, cfg["market_data"], sim_mode=cfg["simulation"]["mode"], plan=plan))
    symbol_seconds = time.perf_counter() - symbol_started
    print(json.dumps({"symbol_resolution_complete": args.variant, "seconds": symbol_seconds,
                      "symbols": len(symbols), "prepared_inputs": bool(prepared_root)}), flush=True)
    # Resolve against the ORIGINAL full plan even for a one-fold benchmark.
    if args.fold_index is not None:
        plan = replace(plan, splits=(plan.splits[args.fold_index],))
    paths = BowakaV2Paths.from_config(cfg, repo_root=wr._REPO_ROOT)
    guard = HoldoutGuard(plan.final_holdout_start, plan.final_holdout_end)
    kwargs = dict(lake_root=lake, feed=cfg["market_data"]["feed"], symbols=symbols,
                  paths=paths, holdout_guard=guard, cached_suppliers=True)
    set_counters_enabled(True)
    start = time.perf_counter()
    with profile_counters_context() as counters:
        restore_fixture = _install_preparation_fixture(args, cfg, plan, lake, symbols) if args.prepared_fixture else lambda: None
        if args.shared:
            kwargs["preparation_cache_root"] = str(args.out / "shared_inputs")
        try:
            contexts = build_fold_contexts(cfg, plan, **kwargs)
            # Finalist holdout prepares in its parent, not in search workers.
            holdout_kwargs = {k: v for k, v in kwargs.items() if k != "preparation_cache_root"}
            holdout = build_holdout_context(cfg, plan, **holdout_kwargs) if args.fold_index is None else None
        finally:
            restore_fixture()  # never replace any function in the timed replay
        all_contexts = [*contexts, *([holdout] if holdout is not None else [])]
        prep_seconds = time.perf_counter() - start
        if args.variant != "baseline" and not args.shared and not args.prepared_fixture:
            from bowaka_v2_lab.optuna.shared_preparation import save_preparation
            for context in all_contexts:
                save_preparation(context, cfg, args.out / "shared_inputs")
        print(json.dumps({"contexts_ready": args.variant, "seconds": prep_seconds,
                          "fold_sessions": [len(c.sessions) for c in all_contexts]}), flush=True)
        records = []
        for repeat in range(args.repeats):
            for arm in args.arms:
                sweep = json.loads((args.experiment / arm / "topn_robustness.json").read_text())
                winner = next(f for f in sweep["finalists"] if f["number"] == sweep["winner_trial"])
                tuned = wr.apply_trial_params(cfg, winner["params"])
                fold_results = []
                for index, context in enumerate(all_contexts):
                    # Use a private deterministic UUID stream, not strategy RNG.
                    ids = random.Random(982451653)
                    uuid.uuid4 = lambda: uuid.UUID(int=ids.getrandbits(128), version=4)
                    is_holdout = index == len(contexts)
                    if is_holdout:
                        guard.enter_final_eval()
                    started = time.perf_counter()
                    try:
                        result = wr._run_fold_backtest_objective(tuned,
                            val_start=context.val_start, val_end=context.val_end,
                            lake_root=lake, feed=cfg["market_data"]["feed"], symbols=symbols, paths=paths, ctx=context)
                    finally:
                        if is_holdout:
                            guard.exit_final_eval()
                    seconds = time.perf_counter() - started
                    fold = fold_result_from_backtest_result(context.fold_id, result)
                    payload = {key: _canonical(getattr(result, key)) for key in (
                        "summary", "trades", "decisions", "candidate_events", "daily_equity",
                        "execution_quality_rows", "quote_coverage_rows", "orders", "fills", "positions")}
                    payload["objective_inputs"] = asdict(fold)
                    name = f"r{repeat}_{arm}_{context.fold_id}"
                    write_json(replay_root / f"{name}.json", payload)
                    record = {"name": name, "seconds": seconds, "trades": len(result.trades),
                              "decisions": len(result.decisions), "candidates": len(result.candidate_events),
                              "orders": len(result.orders), "holdout": is_holdout}
                    records.append(record)
                    if not is_holdout:
                        fold_results.append(fold)
                    print(json.dumps({"replay_complete": record}), flush=True)
                write_json(replay_root / f"r{repeat}_{arm}_objective.json", asdict(compute_objective(fold_results)))
        if not sum(r["trades"] for r in records):
            raise RuntimeError("Vacuous no-trade replay cannot pass the release gate")
        write_json(replay_root / "summary.json", {"status": "ok", "variant": args.variant,
            "shared": args.shared, "prep_seconds": prep_seconds, "records": records,
            "symbol_resolution_seconds": symbol_seconds,
            "preparation_fixture": str(args.prepared_fixture) if args.prepared_fixture else None,
            "fixture_artifact_root": str(getattr(args, "fixture_artifact_root", None)),
            "preparation_contract": ("verified equal-input replay; not independent cold-preparation comparison"
                                     if args.prepared_fixture else "cold or worker-shared preparation"),
            "counters": counters.snapshot(),
            "peak_parent_rss_gib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024**2,
            "canonical_exclusions": ["config_hash", "run_id"],
            "uuid_policy": "same private UUID4 stream for each fold; trading RNG unchanged"})


def _install_preparation_fixture(args, cfg, plan, lake, symbols):
    """Supply verified equal immutable inputs to independent replay engines.

    This is an equal-input replay, not an independent cold-preparation test.
    All substitutions are restored before running a single backtest. Matrix
    freshness, holdout guards and trial-dependent checks stay active.
    """
    if args.shared:
        raise ValueError("Select either a preparation fixture or the worker shared-input path")
    import importlib.util
    import sys
    from bowaka_v2_lab.optuna import fold_context as fc
    from bowaka_v2_lab.data import daily_cache_batch as dc, data_quality as dq
    from bowaka_v2_lab.optuna.calendar_sessions import calendar_sessions_half_open
    try:
        from bowaka_v2_lab.optuna.shared_preparation import load_preparation
    except ModuleNotFoundError:
        # The historical implementation predates these serialization utilities.
        # Import just the checksum/JSON reader, never candidate simulation code.
        package = Path(__file__).resolve().parents[1] / "src" / "bowaka_v2_lab"
        for suffix in ("utils.checkpoints", "optuna.shared_preparation"):
            name = "bowaka_v2_lab." + suffix
            spec = importlib.util.spec_from_file_location(name, package / (suffix.replace(".", "/") + ".py"))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        load_preparation = sys.modules["bowaka_v2_lab.optuna.shared_preparation"].load_preparation
    fixture_args = copy.copy(args)
    fixture_args.out = args.prepared_fixture.parent
    fixture_args.variant = "off"
    # Match the immutable fixture's original identity, independently of the
    # runtime cache size being benchmarked. This never changes fixture inputs.
    fixture_args.matrix_cache_sessions = 32
    fixture_args.matrix_root = Path("/opt/scan_matrix_cache/fast_realism/validation")
    fixture_cfg = resolved_config(fixture_args)
    if getattr(args, "fixture_artifact_root", None):
        # Forensic location in the source identity only, never the replay's
        # output path. Supports preparation saved before the path-guard fix.
        fixture_cfg["paths"]["artifact_root"] = str(args.fixture_artifact_root)
    windows = [(f"f*_{s.val_start}", s.val_start, s.val_end) for s in plan.splits]
    if args.fold_index is None:
        windows.append((f"holdout_{plan.final_holdout_start}", plan.final_holdout_start, plan.final_holdout_end))
    prepared_windows = {}
    for pattern, first, last in windows:
        sessions = calendar_sessions_half_open(first, last)
        matches = list(args.prepared_fixture.glob(pattern))
        if len(matches) != 1:
            raise ValueError("Expected exactly one matching prepared fold")
        prepared = load_preparation(args.prepared_fixture, matches[0].name, fixture_cfg,
                                   feed=cfg["market_data"]["feed"], lake_root=lake, symbols=symbols, sessions=sessions)
        if prepared["startup_dq_failure"] or prepared["startup_dq_report"] is None:
            raise ValueError("Replay preparation must contain a passing cached DQ report")
        prepared_windows[tuple(sessions)] = prepared
    def window(days):
        try:
            return prepared_windows[tuple(days)]
        except KeyError as exc:
            raise ValueError("Preparation requested for a different window") from exc
    original = (fc.build_pit_universe_for_sessions, dc.build_daily_cache_for_sessions_from_lake, dq.build_data_quality_report)
    def universe(days, *a, **kw):
        return window(days)["universe"]
    def daily(root, eligible, days, **kw):
        return window(days)["daily_cache"]
    fc.build_pit_universe_for_sessions = universe
    dc.build_daily_cache_for_sessions_from_lake = daily
    dq.build_data_quality_report = lambda **kw: copy.deepcopy(window(kw["sessions"])["startup_dq_report"])
    def restore():
        fc.build_pit_universe_for_sessions, dc.build_daily_cache_for_sessions_from_lake, dq.build_data_quality_report = original
    return restore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["matrix", "replay"])
    parser.add_argument("--experiment", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--variant", choices=["baseline", "off", "numba"], required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--shared", action="store_true")
    parser.add_argument("--matrix-root", type=Path, help="Existing verified matrix root for separate benchmark outputs")
    parser.add_argument("--matrix-cache-sessions", type=int, default=32,
                        help="Bound the runtime session cache; zero isolates its performance effect")
    parser.add_argument("--fold-index", type=int, help="Benchmark one validation fold only; default replays all folds and holdout")
    parser.add_argument("--arms", nargs="+", choices=["baseline30", "reduced28"], default=["baseline30", "reduced28"])
    parser.add_argument("--prepared-fixture", type=Path, help="Checksummed immutable preparation for equal-input replay or warm benchmark")
    parser.add_argument("--fixture-artifact-root", type=Path, help="Original source preparation's forensic artifact path, if different")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    if os.environ.get("BOWAKA_V2_ALLOW_STALE_SCAN_MATRIX"):
        parser.error("Release checks must never bypass matrix freshness")
    if args.workers < 1 or args.repeats < 1:
        parser.error("workers and repeats must be positive")
    if args.matrix_cache_sessions < 0:
        parser.error("matrix cache sessions must be nonnegative")
    globals()[args.phase](args)


if __name__ == "__main__":
    main()
