"""Fail-closed comparison of the release harness's complete replay artifacts."""
import argparse
import json
import math
from pathlib import Path


def differences(a, b, path="", *, feature_tolerance=0.0, limit=20):
    out = []
    def visit(left, right, where):
        if len(out) >= limit:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            if set(left) != set(right):
                out.append({"path": where, "kind": "keys", "reference": sorted(left), "candidate": sorted(right)})
                return
            for key in sorted(left):
                visit(left[key], right[key], f"{where}/{key}")
        elif isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                out.append({"path": where, "kind": "length", "reference": len(left), "candidate": len(right)})
                return
            for index, (lv, rv) in enumerate(zip(left, right)):
                visit(lv, rv, f"{where}/{index}")
        elif isinstance(left, float) and isinstance(right, float) and math.isnan(left) and math.isnan(right):
            return
        elif left != right or type(left) is not type(right):
            # Tolerance is allowed ONLY for numerical candidate features.
            # Decisions, orders, fills, trades, equity, gates and ranks stay exact.
            feature_path = ("/candidate_events/" in where and any(
                f"/{key}/" in where for key in ("features", "forming_session_bar", "prior_daily_baselines", "intraday_volume_context")))
            if (feature_path and isinstance(left, float) and isinstance(right, float)
                    and math.isclose(left, right, rel_tol=feature_tolerance, abs_tol=feature_tolerance)):
                return
            out.append({"path": where, "kind": "value", "reference": left, "candidate": right})
    visit(a, b, path)
    return out


def compare(reference, candidate, *, feature_tolerance=0.0):
    reference, candidate = Path(reference), Path(candidate)
    am = json.loads((reference / "summary.json").read_text())
    bm = json.loads((candidate / "summary.json").read_text())
    a_files = {p.name for p in reference.glob("*.json") if p.name != "summary.json"}
    b_files = {p.name for p in candidate.glob("*.json") if p.name != "summary.json"}
    issues = []
    if am.get("status") != "ok" or bm.get("status") != "ok":
        issues.append({"kind": "incomplete_replay"})
    if not a_files or a_files != b_files:
        issues.append({"kind": "file_set", "reference": sorted(a_files), "candidate": sorted(b_files)})
    for name in sorted(a_files & b_files):
        mismatch = differences(json.loads((reference / name).read_text()), json.loads((candidate / name).read_text()),
                               name, feature_tolerance=feature_tolerance)
        issues.extend(mismatch)
    a_trades = sum(r["trades"] for r in am["records"])
    b_trades = sum(r["trades"] for r in bm["records"])
    if min(a_trades, b_trades) <= 0:
        issues.append({"kind": "vacuous_no_trade_replay"})
    return {"status": "fail" if issues else "ok", "files_compared": len(a_files & b_files),
            "reference_trades": a_trades, "candidate_trades": b_trades,
            "reference": str(reference), "candidate": str(candidate),
            "feature_tolerance": feature_tolerance, "issues": issues,
            "contract": "Exact decisions, order/rank, IDs, orders, fills, trades, equity and objectives; only config_hash/run_id are excluded by the replay harness."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--feature-tolerance", type=float, default=0.0)
    args = parser.parse_args()
    if args.feature_tolerance < 0:
        parser.error("feature tolerance must be nonnegative")
    report = compare(args.reference, args.candidate, feature_tolerance=args.feature_tolerance)
    with args.out.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
