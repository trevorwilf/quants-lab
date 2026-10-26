"""Paired 30-vs-28 search, launched inside the existing weekly lifecycle/guard.

No lake refresh, matrix rebuild, live deployment, or historical-study mutation.
Each invocation gets new study names and exclusive output directories.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml

LAB = Path(__file__).resolve().parents[1]
REPO = LAB.parents[1]
for src in (LAB / "src", LAB.parent / "bowaka_common" / "src"):
    sys.path.insert(0, str(src))

FROZEN = ("sizing.target_risk_dollars", "exits.time_stop.exit_time")


def source_manifest() -> dict:
    """Include working-tree contents; git HEAD alone misses uncommitted prep."""
    files = list((LAB / "src").rglob("*.py")) + list((LAB.parent / "bowaka_common/src").rglob("*.py"))
    files += [LAB / "notebooks/10_optuna_walkforward.ipynb",
              LAB / "scripts/run_dimension_pruning_experiment.py",
              LAB / "scripts/topn_robustness_sweep.py", LAB / "configs/_fastrealism_study.yml"]
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files) if p.is_file()}


def arm_config(base: dict, arm: str, root: Path, run_id: str) -> dict:
    if arm not in ("baseline30", "reduced28"):
        raise ValueError(arm)
    if base["simulation"]["mode"] != "fast_realism":
        raise ValueError("Experiment requires fast_realism")
    if base["optuna"].get("search_space_overrides"):
        raise ValueError("Baseline must have the original 30-dimensional search")
    cfg = copy.deepcopy(base)
    cfg.pop("_source_path", None)
    cfg["paths"]["artifact_root"] = str(root / arm)
    cfg["optuna"]["study_name_suffix"] = f"prune2_{run_id}_{arm}"
    if arm == "reduced28":
        cfg["optuna"]["search_space_overrides"] = {key: "freeze" for key in FROZEN}
    return cfg


def verify_pair(results: dict) -> dict:
    a, b = results["baseline30"], results["reduced28"]
    if a["study_name"] == b["study_name"]:
        raise RuntimeError("Experiment arms share a study")
    for key in ("dataset_hash", "code_hash", "fold_definitions", "holdout_definition", "seed"):
        av, bv = a["study_metadata"].get(key), b["study_metadata"].get(key)
        if av is None or av != bv:
            raise RuntimeError(f"Incomparable experiment arms: {key}")
    for key in ("feed", "simulation_mode", "n_trials_requested", "n_trials_completed", "n_startup_trials"):
        if a.get(key) is None or a.get(key) != b.get(key):
            raise RuntimeError(f"Incomparable experiment arms: {key}")
    return {
        "status": "complete", "comparable": True,
        "baseline_study": a["study_name"], "reduced_study": b["study_name"],
        "baseline_best_objective": a["best_value"], "reduced_best_objective": b["best_value"],
        "reduced_minus_baseline": b["best_value"] - a["best_value"],
        "interpretation": "One paired search; review per-fold outcomes and robustness. Not a promotion decision.",
    }


def run(run_id: str, trials: int = 5000, startup: int = 500, finalists: int = 128,
        prepare_only: bool = False) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
        raise ValueError("Invalid run ID")
    if not 0 <= startup <= trials or trials < 1 or finalists < 1:
        raise ValueError("Invalid experiment budget")
    from bowaka_v2_lab.optuna.autoconfig import resolve_walkforward_config
    from bowaka_v2_lab.config.loader import load_config

    os.chdir(REPO)
    root = LAB / "artifacts" / "dimension_pruning" / run_id
    root.mkdir(parents=True, exist_ok=False)  # refuse accidental resume/overwrite
    manifest = {"status": "running", "run_id": run_id, "frozen": list(FROZEN),
                "trials_per_arm": trials, "startup_trials": startup, "finalists_per_arm": finalists,
                "arms": {}}
    manifest["source_sha256"] = source_manifest()
    manifest_path = root / "experiment.json"

    def save():
        manifest_path.write_text(json.dumps(manifest, indent=2, default=str), encoding="utf-8")

    save()
    try:
        resolved = resolve_walkforward_config(
            LAB / "configs" / "_fastrealism_study.yml", feed_override="sip",
            mode_override="fast_realism", out_path=root / "base_resolved.yml")
        base = load_config(resolved.path)
        # Pin concrete dates once, before either arm starts. Both use the same lake/matrix.
        if "auto" in (str(base["backtest"]["start_date"]), str(base["backtest"]["end_date"])):
            raise RuntimeError("Experiment dates were not resolved")
        configs = {}
        for arm in ("baseline30", "reduced28"):
            dest = root / arm
            dest.mkdir()
            cfg = arm_config(base, arm, root, run_id)
            cfg["optuna"].update(n_trials=trials, n_startup_trials=startup)
            configs[arm] = dest / "config.yml"
            configs[arm].write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
            manifest["arms"][arm] = {"config": str(configs[arm]), "status": "pending"}
        save()
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join((str(LAB / "src"), str(LAB.parent / "bowaka_common" / "src")))
        # Prove BOTH configs ready before spending the baseline budget.
        for config in configs.values():
            subprocess.run([sys.executable, str(LAB / "scripts" / "check_nb10_ready.py"),
                            "--config", str(config)], cwd=LAB, env=env, check=True)
        # The general readiness script only warns on storage failure. This long
        # parallel experiment requires PostgreSQL and fails before either arm.
        import sqlalchemy
        engine = sqlalchemy.create_engine(base["optuna"]["storage"], connect_args={"connect_timeout": 5})
        try:
            if engine.dialect.name != "postgresql":
                raise RuntimeError("Paired experiment requires PostgreSQL storage")
            with engine.connect() as connection:
                connection.execute(sqlalchemy.text("SELECT 1"))
        finally:
            engine.dispose()
        if prepare_only:
            manifest["status"] = "prepared"
            save()
            print(f"DIMENSION EXPERIMENT PREPARED (no studies launched): {manifest_path}", flush=True)
            return manifest_path
        results = {}
        for arm, config in configs.items():
            if source_manifest() != manifest["source_sha256"]:
                raise RuntimeError("Source/config changed during experiment; refusing an incomparable arm")
            manifest["arms"][arm]["status"] = "running"
            save()
            print(f"DIMENSION EXPERIMENT: {arm}, trials={trials}, output={root / arm}", flush=True)
            subprocess.run([
                sys.executable, "-m", "papermill", str(LAB / "notebooks" / "10_optuna_walkforward.ipynb"),
                str(root / arm / "executed.ipynb"), "-k", "python3", "--cwd", str(LAB),
                "--log-output", "--autosave-cell-every", "30",
                "-p", "CONFIG_PATH", str(config), "-p", "N_TRIALS", str(trials),
                "-p", "N_STARTUP_TRIALS", str(startup), "-p", "N_FINALISTS", str(finalists),
                "-p", "FEED", "sip", "-p", "MODE_OVERRIDE", "fast_realism",
                "-p", "TOPN_OUTPUT_PATH", str(root / arm / "topn_robustness.md"),
            ], cwd=LAB, env=env, check=True)
            files = list((root / arm / "optuna").glob("bowaka_v2_*__prune2_" + run_id + "_" + arm + ".json"))
            if len(files) != 1:
                raise RuntimeError(f"Expected one completed study summary for {arm}, found {len(files)}")
            results[arm] = json.loads(files[0].read_text(encoding="utf-8"))
            if results[arm].get("status") != "ok" or results[arm].get("n_trials_completed") != trials:
                raise RuntimeError(f"Incomplete or invalid {arm} study")
            manifest["arms"][arm].update(status="complete", result=str(files[0]))
            save()
        manifest.update(verify_pair(results))
        if source_manifest() != manifest["source_sha256"]:
            raise RuntimeError("Source/config changed during experiment")
        save()
        print(f"DIMENSION EXPERIMENT COMPLETE: {manifest_path}", flush=True)
        return manifest_path
    except BaseException as exc:
        manifest.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        save()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", default=dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    parser.add_argument("--trials", type=int, default=5000)
    parser.add_argument("--startup", type=int, default=500)
    parser.add_argument("--finalists", type=int, default=128)
    parser.add_argument("--prepare-only", action="store_true", help="resolve both arms and check readiness; never launch a study")
    args = parser.parse_args()
    run(args.run_id, args.trials, args.startup, args.finalists, args.prepare_only)
