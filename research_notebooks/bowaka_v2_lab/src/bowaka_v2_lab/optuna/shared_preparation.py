"""Run-scoped, checksummed preparation for spawned workers (no pickled code).

The parent publishes completed immutable inputs before spawning. Workers rebuild
their own suppliers and mutable caches; no fork of a notebook process is needed.
The temporary directory is unique to a dispatch and cannot become a stale cache
on a subsequent run. JSON preserves universe order explicitly as lists of pairs.
"""
from __future__ import annotations

from dataclasses import asdict
import datetime as dt
import hashlib
import json
from pathlib import Path

import pandas as pd

from ..utils.checkpoints import atomic_json, digest
from ..universe.builder import UniverseRecord


def preparation_identity(cfg, *, feed, lake_root, symbols, sessions):
    return digest({"cfg": {k: v for k, v in cfg.items() if k != "_source_path"},
                   "feed": feed, "lake": str(lake_root), "symbols": list(symbols),
                   "sessions": [str(s) for s in sessions]})


def save_preparation(ctx, cfg, root: Path):
    folder = root / ctx.fold_id
    folder.mkdir(parents=True, exist_ok=False)
    universe = []
    for day, records in ctx.universe_by_session.items():
        if not all(isinstance(r, UniverseRecord) for r in records.values()):
            raise TypeError("Shared preparation requires PIT UniverseRecord inputs")
        universe.append([day.isoformat(), [[symbol, asdict(record)] for symbol, record in records.items()]])
    for day, frame in ctx.daily_cache_by_session.items():
        frame.to_parquet(folder / f"daily_{day}.parquet", index=True)
    atomic_json(folder / "inputs.json", {
        "universe": universe, "startup_dq_report": ctx.startup_dq_report,
        "startup_dq_failure": ctx.startup_dq_failure,
    })
    checksums = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}
    atomic_json(folder / "manifest.json", {
        "schema_version": 1, "identity": preparation_identity(
            cfg, feed=ctx.feed, lake_root=ctx.lake_root, symbols=ctx.symbols, sessions=ctx.sessions),
        "checksums": checksums,
    })


def load_preparation(root, fold_id, cfg, *, feed, lake_root, symbols, sessions):
    folder = Path(root) / fold_id
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    identity = preparation_identity(cfg, feed=feed, lake_root=lake_root, symbols=symbols, sessions=sessions)
    if manifest.get("schema_version") != 1 or manifest.get("identity") != identity:
        raise ValueError("Shared fold preparation identity mismatch")
    required = {"inputs.json", *(f"daily_{s}.parquet" for s in sessions)}
    if set(manifest.get("checksums", {})) != required:
        raise ValueError("Incomplete shared fold preparation")
    for name, expected in manifest["checksums"].items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Corrupt shared fold preparation: {name}")
    payload = json.loads((folder / "inputs.json").read_text(encoding="utf-8"))
    payload["universe"] = {
        dt.date.fromisoformat(day): {symbol: UniverseRecord(**record) for symbol, record in records}
        for day, records in payload["universe"]
    }
    payload["daily_cache"] = {s: pd.read_parquet(folder / f"daily_{s}.parquet") for s in sessions}
    return payload
