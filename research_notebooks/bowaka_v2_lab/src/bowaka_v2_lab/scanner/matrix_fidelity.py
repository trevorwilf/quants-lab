"""Exhaustive, bounded-memory matrix comparison for the Numba release gate."""
from pathlib import Path
import json

import numpy as np
import pandas as pd

from .scan_matrix import (
    DYNAMIC_FLOAT64_COLUMNS, DYNAMIC_INT64_COLUMNS, DYNAMIC_UINT8_COLUMNS,
    STATIC_FLOAT64_COLUMNS, STATIC_INT8_COLUMNS,
)


def _required_columns():
    columns = {"scan_timestamps_ns.int64.npy", "symbol_ids.int32.npy"}
    for prefix, names in (("dyn_f64", DYNAMIC_FLOAT64_COLUMNS),
                          ("dyn_i64", DYNAMIC_INT64_COLUMNS),
                          ("dyn_u8", DYNAMIC_UINT8_COLUMNS),
                          ("stat_f64", STATIC_FLOAT64_COLUMNS),
                          ("stat_i8", STATIC_INT8_COLUMNS)):
        columns.update(f"{prefix}__{name}.npy" for name in names)
    return columns


def _sessions(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    sessions = manifest.get("sessions")
    if not isinstance(sessions, list) or len(set(sessions)) != len(sessions):
        raise ValueError("Missing or duplicate manifest sessions")
    # Only compare declared sessions; obsolete partitions are not runtime inputs.
    for day in sessions:
        import datetime
        if datetime.date.fromisoformat(day).isoformat() != day:
            raise ValueError("Invalid manifest session")
    return manifest, sorted(f"session={s}" for s in sessions)


def compare_matrix_stores(reference, candidate, *, atol=1e-10, rtol=1e-10, chunk_rows=32):
    reference, candidate = Path(reference), Path(candidate)
    if chunk_rows < 1 or atol < 0 or rtol < 0:
        raise ValueError("Invalid comparison limits")
    am, a_sessions = _sessions(reference)
    bm, b_sessions = _sessions(candidate)
    issues = []
    compared_cells = 0
    max_abs = 0.0
    if not a_sessions or a_sessions != b_sessions:
        return {"status": "fail", "issues": [{"kind": "session_set", "reference": a_sessions, "candidate": b_sessions}]}
    for key in ("matrix_version", "feed", "scope", "columns"):
        if am.get(key) != bm.get(key):
            issues.append({"kind": "manifest", "field": key})
    for key in set(am.get("dataset_lineage_components", {})) | set(bm.get("dataset_lineage_components", {})):
        if key != "lab_config_hash" and am.get("dataset_lineage_components", {}).get(key) != bm.get("dataset_lineage_components", {}).get(key):
            issues.append({"kind": "data_lineage", "field": key})
    for session in a_sessions:
        left, right = reference / session, candidate / session
        a_files = sorted(p.name for p in left.glob("*.npy"))
        b_files = sorted(p.name for p in right.glob("*.npy"))
        if a_files != b_files or not _required_columns().issubset(a_files):
            issues.append({"session": session, "kind": "column_set"})
            continue
        for name in ("universe_meta.parquet", "daily_baselines.parquet"):
            try:
                if name == "universe_meta.parquet" and not (left / name).is_file():
                    raise AssertionError("required universe metadata missing")
                if (left / name).exists() != (right / name).exists():
                    raise AssertionError("metadata presence differs")
                if (left / name).exists():
                    pd.testing.assert_frame_equal(pd.read_parquet(left / name), pd.read_parquet(right / name), check_exact=True)
            except AssertionError as exc:
                issues.append({"session": session, "column": name, "kind": "metadata", "detail": str(exc)[:1000]})
        for name in a_files:
            a = np.load(left / name, mmap_mode="r", allow_pickle=False)
            b = np.load(right / name, mmap_mode="r", allow_pickle=False)
            if a.dtype != b.dtype or a.shape != b.shape:
                issues.append({"session": session, "column": name, "kind": "dtype_or_shape"})
                continue
            for start in range(0, len(a), chunk_rows):
                av, bv = a[start:start + chunk_rows], b[start:start + chunk_rows]
                compared_cells += av.size
                if np.issubdtype(a.dtype, np.floating):
                    equal = ((np.isnan(av) & np.isnan(bv))
                             | (np.isposinf(av) & np.isposinf(bv))
                             | (np.isneginf(av) & np.isneginf(bv)))
                    finite = np.isfinite(av) & np.isfinite(bv)
                    if finite.any():
                        diff = np.abs(av[finite] - bv[finite])
                        max_abs = max(max_abs, float(diff.max()))
                        equal[finite] = diff <= atol + rtol * np.abs(av[finite])
                else:
                    equal = av == bv
                if not np.all(equal):
                    index = tuple(int(v) for v in np.argwhere(~equal)[0])
                    absolute_index = (start + index[0], *index[1:])
                    issues.append({"session": session, "column": name, "kind": "values",
                                   "index": absolute_index, "reference": str(a[absolute_index]),
                                   "candidate": str(b[absolute_index])})
                    break
    return {"status": "fail" if issues else "ok", "sessions": len(a_sessions),
            "compared_cells": compared_cells, "max_absolute_error": max_abs,
            "atol": atol, "rtol": rtol, "issues": issues,
            "scope": "Numerical/structural matrix fidelity only; fixed-parameter trading-decision replay is also required."}
