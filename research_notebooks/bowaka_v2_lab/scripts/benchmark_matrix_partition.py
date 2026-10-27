"""Sequential real-session OFF/ON build timing; never writes production stores.

This is one session and one pair, not a whole-weekend throughput projection.
The full release gate additionally compares every historical matrix partition
and replays fixed trading parameters against the original implementation.
"""
import argparse
import copy
import datetime as dt
import json
from pathlib import Path
import time

from validate_performance_release import resolved_config, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--session", type=dt.date.fromisoformat, required=True)
    args = parser.parse_args()
    import numba
    from bowaka_v2_lab.data.lineage import resolve_lake_root
    from bowaka_v2_lab.features import _numba_scan_features as kernels
    from bowaka_v2_lab.scanner import scan_matrix as sm
    from bowaka_v2_lab.scanner.matrix_fidelity import compare_matrix_stores

    if not kernels._NUMBA_AVAILABLE or numba.config.DISABLE_JIT:
        raise RuntimeError("Real compiled Numba is required")
    original_root = Path("/opt/scan_matrix_cache/fast_realism/validation")
    original_manifest = json.loads((original_root / "manifest.json").read_text())
    if str(args.session) not in original_manifest["sessions"]:
        raise ValueError("Benchmark session must be in the original validation matrix")
    args.variant, args.matrix_root = "off", None
    cfg = resolved_config(args)
    lake = resolve_lake_root(cfg)
    args.out.mkdir(parents=True, exist_ok=False)
    # Use the production builder's ordinary PIT daily-cache warm-up for both.
    # No numerical code or lake supplier is replaced.
    sm._prewarm_pit_daily_cache([args.session], cfg, lake)
    original_kernel = kernels.build_session_columns_nb
    calls = []
    def counted(*a, **kw):
        calls.append(1)
        return original_kernel(*a, **kw)
    kernels.build_session_columns_nb = counted
    records = []
    try:
        for enabled in (False, True):
            variant = "on" if enabled else "off"
            tuned = copy.deepcopy(cfg)
            tuned["optuna"]["acceleration"]["numba"]["enabled"] = enabled
            root = args.out / variant
            root.mkdir(exist_ok=False)
            calls.clear()
            print(json.dumps({"building": variant, "session": str(args.session)}), flush=True)
            started = time.perf_counter()
            fragment = sm.build_session_partition(args.session, tuned, lake,
                cfg["market_data"]["feed"], store_root=root, scope="validation")
            seconds = time.perf_counter() - started
            if not fragment["n_symbols"] or not fragment["n_scans"]:
                raise RuntimeError("Empty partition is not a valid timing test")
            if enabled and (not calls or not original_kernel.nopython_signatures):
                raise RuntimeError("Compiled kernel was not executed")
            manifest = copy.deepcopy(original_manifest)
            manifest["sessions"] = [str(args.session)]
            # Comparator metadata only. No parity proof is generated and these
            # isolated timing stores must never be installed as runtime stores.
            manifest["benchmark_only"] = True
            write_json(root / "manifest.json", manifest)
            record = {"variant": variant, "seconds": seconds,
                      "symbols": fragment["n_symbols"], "scans": fragment["n_scans"],
                      "numba_calls": len(calls)}
            records.append(record)
            print(json.dumps({"partition_complete": record}), flush=True)
    finally:
        kernels.build_session_columns_nb = original_kernel
    comparison = compare_matrix_stores(args.out / "off", args.out / "on")
    write_json(args.out / "comparison.json", comparison)
    report = {"status": comparison["status"], "session": str(args.session),
              "records": records, "speedup": records[0]["seconds"] / records[1]["seconds"],
              "scope": "One real validation session, OFF then ON, one worker; ordinary PIT warm-up; no full-run projection."}
    write_json(args.out / "summary.json", report)
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
