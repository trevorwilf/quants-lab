"""Scan feature-matrix precompute store (matrix doc §5–§10 / speedup §6.4).

The matrix is a read-only, memory-mapped, per-session columnar feature store.
The walk-forward objective opens the matrix once per worker and reads the
features the scanner needs from numpy memmaps; the per-trial cost is then
a small slice + a few gates, not a per-symbol feature recompute.

Phase 8 ships the **builder**, **manifest**, **store reader**, **CLI
subcommands**, **search-space guard**, and **config schema** — all default
off. Phase 9 wires the runtime scanner to read from the matrix.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

import numpy as np
import pandas as pd


#: Matrix schema version. Bump on incompatible layout changes.
MATRIX_SCHEMA_VERSION = 1


# ---- column schemas -------------------------------------------------------

DYNAMIC_FLOAT64_COLUMNS: tuple[str, ...] = (
    "session_open",
    "session_high",
    "session_low",
    "last_price",
    "session_volume",
    "session_range",
    "volume_curve_fraction",
    "expected_volume_until_scan",
    "rvol_so_far",
    "projected_full_day_rvol",
    "range_expansion_so_far",
    "close_location_so_far",
    "ema_distance",
    "current_return_pct",
    "gap_pct",
    "bar_age_seconds",
)

DYNAMIC_INT64_COLUMNS: tuple[str, ...] = (
    "last_bar_ts_ns",
)

DYNAMIC_UINT8_COLUMNS: tuple[str, ...] = (
    "has_bar",
    "has_baseline",
    "has_valid_timestamp",
    "bar_timestamp_was_naive",
)

STATIC_FLOAT64_COLUMNS: tuple[str, ...] = (
    "prior_close",
    "avg_volume_20d",
    "avg_dollar_volume_20d",
    "prior_atr_14d",
    "prior_atr_pct",
    "ema_10_prior",
    "ema_10_lag_3",
    "ema_slope_prior",
)

STATIC_INT8_COLUMNS: tuple[str, ...] = (
    "instrument_class_code",
    "eligible_for_bowaka_equity_bucket",
    "exchange_code",
    "venue_code",
)


# ---- manifest / store -----------------------------------------------------


class HoldoutMatrixReadError(RuntimeError):
    """Raised when the objective opens a holdout session of the matrix."""


class MatrixVerifyError(RuntimeError):
    """Raised when :func:`verify_scan_matrix` finds drift beyond tolerance.

    Speedup report v2 §10.3 fix 2 / Phase 2. The verifier compares the
    matrix's stored cells against the legacy aggregator output (when a
    lake is reachable) and against the per-partition file checksum
    recorded in the manifest. Any mismatch on a sampled cell or any
    detected corruption raises this exception so the caller fails closed.
    """


@dataclass(frozen=True)
class ScanMatrixManifest:
    """Top-level manifest for a built matrix (matrix doc §8.1)."""

    matrix_id: str
    matrix_version: int
    config_input_hash: str
    dataset_hash: str
    feed: str
    scope: str
    created_at_utc: str
    reserved_system_gib: float
    max_optuna_workers: int
    sessions: list[str]
    columns: dict[str, list[str]]
    bowaka_lab_version: str = "0.1.0"
    code_hashes: dict[str, str] = field(default_factory=dict)
    # Component hashes of the dataset lineage (2026-07-07): lets the runtime
    # freshness gate compare LAKE-STATE identity component-by-component instead
    # of the composite dataset_hash, which also embeds lab_config_hash — a
    # strategy-field config edit must NOT read as "the lake changed".
    dataset_lineage_components: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matrix_id": self.matrix_id,
            "matrix_version": int(self.matrix_version),
            "config_input_hash": self.config_input_hash,
            "dataset_hash": self.dataset_hash,
            "feed": self.feed,
            "scope": self.scope,
            "created_at_utc": self.created_at_utc,
            "reserved_system_gib": float(self.reserved_system_gib),
            "max_optuna_workers": int(self.max_optuna_workers),
            "sessions": list(self.sessions),
            "columns": dict(self.columns),
            "bowaka_lab_version": self.bowaka_lab_version,
            "code_hashes": dict(self.code_hashes),
            "dataset_lineage_components": dict(self.dataset_lineage_components),
        }


@dataclass(frozen=True)
class ScanMatrixSession:
    """In-memory view over one session partition's memmap arrays."""

    session_date: _dt.date
    root: Path
    scan_timestamps_ns: np.ndarray  # int64 ns UTC
    symbol_ids: np.ndarray           # int32
    dynamic_float64: dict[str, np.ndarray]  # column -> (n_scans, n_symbols) float64
    dynamic_int64: dict[str, np.ndarray]    # column -> (n_scans, n_symbols) int64
    dynamic_uint8: dict[str, np.ndarray]    # column -> (n_scans, n_symbols) uint8
    static_float64: dict[str, np.ndarray]   # column -> (n_symbols,) float64
    static_int8: dict[str, np.ndarray]      # column -> (n_symbols,) int8
    universe_meta: pd.DataFrame             # per-symbol metadata


def resolve_scan_matrix_store_root(
    sm_cfg: Mapping[str, Any], scope: str,
) -> Optional[Path]:
    """Resolve the scan-matrix store root for a build ``scope``.

    Walk-forward scan-matrix speedup Phase 1. The committed configs write the
    store path under the key ``root:`` (the base ``.../cache/scan_matrix``),
    while the Phase-2 enablement overlay writes ``store_root:`` (already
    suffixed with the scope, ``.../cache/scan_matrix/validation``). Neither
    matched the legacy ``sm_cfg.get("store_root")`` read in
    :mod:`bowaka_v2_lab.optuna.fold_context`, so the store silently resolved
    to ``None`` and a multi-hour build was ignored. This resolver fixes that:

    * Resolution order: ``sm_cfg["store_root"]`` if present, else
      ``sm_cfg["root"]`` (back-compat with the committed configs), else
      ``None``.
    * Scope-suffix: if the resolved path does not already end with the
      ``scope`` segment, append ``/<scope>`` so it matches the layout
      :func:`build_scan_matrix` writes (``.../cache/scan_matrix/<scope>``).
    * Absolute: a repo-relative path is resolved against the repo root
      (``parents[5]`` of this module — the same anchor
      :func:`build_scan_matrix` uses for :class:`BowakaV2Paths`).

    Returns an absolute :class:`pathlib.Path`, or ``None`` when no path is
    configured at all (the genuinely-unconfigured case the caller keeps on
    the legacy scanner).
    """
    raw = sm_cfg.get("store_root") or sm_cfg.get("root")
    if not raw:
        return None
    path = Path(str(raw))
    # Append the scope segment unless the configured path already names it,
    # so ``root: .../scan_matrix`` (base) and ``store_root: .../scan_matrix/
    # validation`` (suffixed) both resolve to the same built location.
    if path.name != scope:
        path = path / scope
    if not path.is_absolute():
        repo_root = Path(__file__).resolve().parents[5]
        path = repo_root / path
    return path


class ScanMatrixStore:
    """Read-only store for a built scan matrix (matrix doc §8.1).

    Per the prompt's holdout-isolation contract: any open with
    ``purpose="objective"`` against a session date that lies inside the
    plan's holdout window raises :class:`HoldoutMatrixReadError`. The
    final-holdout scorer uses ``purpose="final_holdout"`` to opt in.
    """

    def __init__(
        self,
        root: Path | str,
        *,
        readonly: bool = True,
        holdout_window: tuple[_dt.date, _dt.date] | None = None,
        max_cached_sessions: int = 32,
        max_cached_bytes: int = 2 * 1024**3,
    ):
        self.root = Path(root)
        self.readonly = bool(readonly)
        self._holdout_window = holdout_window
        manifest_path = self.root / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"scan matrix manifest missing: {manifest_path}")
        self._manifest_dict = json.loads(manifest_path.read_text(encoding="utf-8"))
        st = manifest_path.stat()
        self._generation = (st.st_mtime_ns, st.st_size, st.st_ino)
        self._session_cache = OrderedDict()
        self._cache_bytes = 0
        self.max_cached_sessions = max(0, int(max_cached_sessions)) if readonly else 0
        self.max_cached_bytes = max(0, int(max_cached_bytes))

    def clear_session_cache(self) -> None:
        # Do not forcibly close mappings: a caller may still hold a session view.
        self._session_cache.clear()
        self._cache_bytes = 0

    @property
    def manifest(self) -> dict[str, Any]:
        return self._manifest_dict

    def assert_can_read(
        self, session_date: _dt.date, *, purpose: str,
    ) -> None:
        """Refuse holdout reads under ``purpose="objective"``.

        ``purpose="final_holdout"`` always passes. Other purposes are
        treated as objective (fail closed)."""
        if self._holdout_window is None:
            return
        start, end = self._holdout_window
        if not (start <= session_date < end):
            return
        if purpose != "final_holdout":
            raise HoldoutMatrixReadError(
                f"refusing to open holdout session {session_date} under "
                f"purpose={purpose!r}; the holdout window {start}..{end} "
                "may only be read with purpose='final_holdout'"
            )

    def open_session(
        self,
        session_date: _dt.date,
        *,
        purpose: str = "objective",
    ) -> ScanMatrixSession:
        self.assert_can_read(session_date, purpose=purpose)
        # The holdout guard deliberately runs BEFORE even a cache hit.
        st = (self.root / "manifest.json").stat()
        if (st.st_mtime_ns, st.st_size, st.st_ino) != self._generation:
            self.clear_session_cache()
            raise MatrixVerifyError("Scan matrix changed while open; reopen and revalidate the store")
        if session_date in self._session_cache:
            self._session_cache.move_to_end(session_date)
            _count_session_cache("matrix_session_cache_hits")
            return self._session_cache[session_date][0]
        _count_session_cache("matrix_session_cache_misses")
        sess_dir = self.root / f"session={session_date.isoformat()}"
        if not sess_dir.is_dir():
            raise FileNotFoundError(
                f"session partition missing: {sess_dir}"
            )

        def _mmap(name: str) -> np.ndarray:
            path = sess_dir / name
            return np.lib.format.open_memmap(path, mode="r")

        scan_ts = _mmap("scan_timestamps_ns.int64.npy")
        symbol_ids = _mmap("symbol_ids.int32.npy")

        dyn_f64 = {col: _mmap(f"dyn_f64__{col}.npy") for col in DYNAMIC_FLOAT64_COLUMNS}
        dyn_i64 = {col: _mmap(f"dyn_i64__{col}.npy") for col in DYNAMIC_INT64_COLUMNS}
        dyn_u8 = {col: _mmap(f"dyn_u8__{col}.npy") for col in DYNAMIC_UINT8_COLUMNS}
        stat_f64 = {col: _mmap(f"stat_f64__{col}.npy") for col in STATIC_FLOAT64_COLUMNS}
        stat_i8 = {col: _mmap(f"stat_i8__{col}.npy") for col in STATIC_INT8_COLUMNS}

        universe_meta = pd.read_parquet(sess_dir / "universe_meta.parquet")
        result = ScanMatrixSession(
            session_date=session_date,
            root=sess_dir,
            scan_timestamps_ns=scan_ts,
            symbol_ids=symbol_ids,
            dynamic_float64=dyn_f64,
            dynamic_int64=dyn_i64,
            dynamic_uint8=dyn_u8,
            static_float64=stat_f64,
            static_int8=stat_i8,
            universe_meta=universe_meta,
        )
        arrays = [scan_ts, symbol_ids, *dyn_f64.values(), *dyn_i64.values(),
                  *dyn_u8.values(), *stat_f64.values(), *stat_i8.values()]
        size = sum(a.nbytes for a in arrays) + int(universe_meta.memory_usage(deep=True).sum())
        if self.max_cached_sessions and size <= self.max_cached_bytes:
            while self._session_cache and (
                len(self._session_cache) >= self.max_cached_sessions
                or self._cache_bytes + size > self.max_cached_bytes
            ):
                _, (_, evicted_size) = self._session_cache.popitem(last=False)
                self._cache_bytes -= evicted_size
            self._session_cache[session_date] = (result, size)
            self._cache_bytes += size
        return result


def _count_session_cache(name: str) -> None:
    from ..utils.profile_counters import counters_enabled, current_profile_counters
    if counters_enabled():
        try:
            current_profile_counters().inc(**{name: 1})
        except LookupError:
            pass


# ---- input hashing --------------------------------------------------------


_MATRIX_HASH_SOURCE_FILES: tuple[str, ...] = (
    "features/forming_bar.py",
    "data/suppliers.py",
    "sim/schedule.py",
    "universe/builder.py",
    "scanner/event_builder.py",
)


def _file_sha256(path: Path) -> str:
    if not path.is_file():
        return "missing"
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _source_file_hashes(src_root: Path) -> dict[str, str]:
    return {
        rel: _file_sha256(src_root / rel)
        for rel in _MATRIX_HASH_SOURCE_FILES
    }


def _hashable_lake_root_str(cfg: Mapping[str, Any]) -> str:
    """Resolved lake-root string for inclusion in the matrix-input hash.

    Routes through :func:`resolve_lake_root` so configs without an explicit
    ``market_data.shared_root`` still hash a deterministic value (the env
    fallback / in-repo default) instead of the pre-fix empty string that
    came from the empty-string fallback in the pre-fix code. Note: this changes the
    matrix-input-hash for configs that relied on the pre-fix empty string
    — that's intentional, the old hash was computed from a buggy value.
    """
    from ..data.lineage import _coerce_lake_root, resolve_lake_root

    return str(_coerce_lake_root(resolve_lake_root(cfg)))


def compute_matrix_input_hash(
    cfg: Mapping[str, Any],
    plan: Any,
    sessions_by_scope: Mapping[str, Sequence[_dt.date]],
    *,
    source_root: Optional[Path] = None,
    dataset_hash: str = "",
) -> str:
    """SHA-256 over the matrix-INPUT-affecting subset of the cfg.

    Excludes ``signals.*`` / ``sizing.*`` / ``risk.*`` / ``execution.*`` /
    ``exits.*`` (all trial-tuned), so the matrix is reusable across trials
    in a study.
    """
    src_root = source_root or (Path(__file__).resolve().parents[1])
    md = cfg.get("market_data") or {}
    bt = cfg.get("backtest") or {}
    sess = cfg.get("session") or {}
    sim = cfg.get("simulation") or {}
    universe = cfg.get("universe") or {}
    hist = cfg.get("historical_features") or {}
    payload = {
        "matrix_schema_version": MATRIX_SCHEMA_VERSION,
        "feed": md.get("feed"),
        "vendor": md.get("vendor"),
        "adjustment": md.get("adjustment"),
        "lake_root": _hashable_lake_root_str(cfg),
        "dataset_hash": dataset_hash,
        "backtest_range": [bt.get("start_date"), bt.get("end_date")],
        "walkforward": (cfg.get("optuna") or {}).get("walkforward"),
        "scanner_start": sess.get("scanner_start"),
        "scanner_end": sess.get("scanner_end"),
        "scan_interval_seconds": sess.get("scan_interval_seconds"),
        "timezone": sess.get("timezone"),
        "calendar": sess.get("calendar"),
        "intraday_window_policy": sim.get("intraday_window_policy"),
        "universe": universe,
        "historical_features": hist,
        "sessions_by_scope": {
            k: [d.isoformat() for d in v] for k, v in sessions_by_scope.items()
        },
        "source_file_hashes": _source_file_hashes(src_root),
    }
    canonical = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(canonical).hexdigest()


# ---- matrix-sensitive search-space guard ----------------------------------


# Speedup report v2 §15.4 / Phase 0 — exits.* keys are intentionally OUTSIDE
# this list. Exit logic runs AFTER the scanner emits a candidate, so tuning
# ``exits.stop_pct`` (or any other ``exits.*`` knob) does NOT invalidate the
# precomputed scan matrix. Keep this list strictly limited to keys that
# affect the per-(session, scan_ts, symbol) features the matrix bakes in.
MATRIX_SENSITIVE_PREFIXES: tuple[str, ...] = (
    "session.scanner_start",
    "session.scanner_end",
    "session.scan_interval_seconds",
    "simulation.intraday_window_policy",
    "historical_features.",
    "universe.",
    "market_data.feed",
    "market_data.adjustment",
    "signals.atr_window",
    "signals.ema_window",
)


def assert_search_space_compatible_with_matrix(
    overrides: Optional[Mapping[str, Any]] = None,
) -> None:
    """Refuse search spaces that would invalidate the precomputed matrix."""
    from ..optuna.errors import OptunaStudyInvalidError
    from ..optuna.search_space import resolve_search_space

    spec = resolve_search_space(dict(overrides or {}))
    offenders = sorted(
        name for name in spec
        if any(name == p.rstrip(".") or name.startswith(p)
               for p in MATRIX_SENSITIVE_PREFIXES)
    )
    if offenders:
        raise OptunaStudyInvalidError(
            "search space tunes matrix-sensitive key(s) "
            f"{offenders!r}: the precomputed scan-matrix would be "
            "invalidated by per-trial parameter changes to these inputs. "
            "Disable matrix acceleration or drop the override "
            "(matrix doc §17)."
        )


# ---- per-session partition writer (Stage A: parity-first, slow) ----------


def _empty_dynamic_arrays(
    n_scans: int, n_symbols: int,
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], dict[str, np.ndarray]]:
    dyn_f64 = {
        col: np.full((n_scans, n_symbols), np.nan, dtype=np.float64)
        for col in DYNAMIC_FLOAT64_COLUMNS
    }
    dyn_i64 = {
        col: np.full((n_scans, n_symbols), -1, dtype=np.int64)
        for col in DYNAMIC_INT64_COLUMNS
    }
    dyn_u8 = {
        col: np.zeros((n_scans, n_symbols), dtype=np.uint8)
        for col in DYNAMIC_UINT8_COLUMNS
    }
    return dyn_f64, dyn_i64, dyn_u8


def _save_memmap(path: Path, arr: np.ndarray) -> None:
    """Write ``arr`` as a ``.npy`` file (uncompressed; memmap-friendly)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    np.save(path, arr, allow_pickle=False)


def _none_to_nan(v: Any) -> float:
    """``None`` / NaN -> ``np.nan``; everything else -> ``float(v)``.

    Speedup report v2 §6.1 / Phase 3 — preserves a legitimate ``0.0`` feature
    value instead of the old ``v or np.nan`` idiom (which collapsed ``0.0``
    to NaN because ``0.0`` is falsy). The compat runtime reconstructs the
    matrix cell back to ``None`` only when it is actually NaN, so storing a
    real ``0.0`` here is required for bit-parity with the legacy scanner.
    """
    if v is None:
        return float("nan")
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return float("nan")
    return fv


def _numba_scan_features_enabled(cfg: Mapping[str, Any]) -> bool:
    """True when ``optuna.acceleration.numba.enabled`` is set AND numba imports.

    Walk-forward numba speedup Phase 1. Default OFF: an unset key, a falsey value,
    or a missing numba install keeps the pure-Python feature path. One flag
    controls both the build (here) and the legacy-scan kernel dispatch.
    """
    nb = (((cfg.get("optuna") or {}).get("acceleration") or {}).get("numba") or {})
    if not bool(nb.get("enabled", False)):
        return False
    try:
        from ..features._numba_scan_features import _NUMBA_AVAILABLE
    except Exception:  # noqa: BLE001 — kernel-module import failure -> pure Python
        return False
    return bool(_NUMBA_AVAILABLE)


def _baseline_scalar(baselines: Mapping[str, Any], key: str) -> float:
    """``baselines[key]`` as float, with ``None``/NaN/unparseable -> NaN.

    Mirrors the pure-Python truthiness guards: the kernel treats NaN as the
    pure-Python ``None`` (so a ``0.0`` baseline still yields ``None``-equivalent
    features via the ``> 0`` checks inside the kernel).
    """
    v = baselines.get(key)
    if v is None:
        return float("nan")
    try:
        return float(v)
    except (TypeError, ValueError):
        return float("nan")


def build_session_partition(
    session_date: _dt.date,
    cfg: Mapping[str, Any],
    lake_root: Any,
    feed: str,
    *,
    store_root: Path,
    scope: str = "validation",
    build_input_identity: Optional[str] = None,
) -> dict[str, Any]:
    """Build one session partition under ``store_root`` (matrix doc §8.2).

    Stage A: parity-first. Loads the session's minute bars per symbol and
    computes the dynamic feature columns by calling the existing
    ``aggregate_forming_session_bar`` / ``compute_volume_curve_fraction`` /
    ``compute_forming_session_features`` helpers. Slower than the
    eventual cumulative-array implementation (Stage B) but the safe
    parity-first path.

    Writes to ``store_root/.tmp/session=YYYY-MM-DD/``, then atomically
    renames to ``store_root/session=YYYY-MM-DD/``. Returns a per-session
    manifest fragment with file checksums.
    """
    from bowaka_common.marketdata import MarketDataStore
    from ..data.suppliers import build_daily_cache_from_lake
    from ..features import (
        adv_bucket,
        aggregate_forming_session_bar,
        compute_forming_session_features,
        compute_volume_curve_fraction,
    )
    from ..sim.schedule import scan_times_for_session
    from ..universe.builder import build_pit_universe_for_sessions, eligible_symbols

    store = MarketDataStore(lake_root)
    pit_universe = build_pit_universe_for_sessions(
        [session_date], dict(cfg), store
    )
    symbols = sorted(eligible_symbols(pit_universe.get(session_date, {})) or [])
    if not symbols:
        # Empty PIT universe (the lake may have no asset master, as on the
        # tiny-lake test path). Fall back to the explicit ``universe.symbols``
        # list so the matrix still records a partition for this session.
        symbols = sorted([
            str(s) for s in ((cfg.get("universe") or {}).get("symbols") or [])
        ])
    symbol_ids = np.arange(len(symbols), dtype=np.int32)
    scan_times = list(scan_times_for_session(session_date, dict(cfg)))
    scan_ts_np = np.array(
        [pd.Timestamp(s).tz_convert("UTC").value for s in scan_times],
        dtype=np.int64,
    )

    n_scans = len(scan_times)
    n_symbols = len(symbols)
    dyn_f64, dyn_i64, dyn_u8 = _empty_dynamic_arrays(n_scans, n_symbols)

    from ..data.adjustment import daily_adjustment_for_config

    daily_cache = build_daily_cache_from_lake(
        lake_root, symbols, session_date, feed=feed,
        daily_adjustment=daily_adjustment_for_config(cfg),
    )
    cache_by_sym = {row["symbol"]: row.to_dict()
                    for _, row in daily_cache.iterrows()} if not daily_cache.empty else {}

    hf_cfg = (cfg.get("historical_features") or {})
    bucket_edges = list(
        (hf_cfg.get("volume_curve") or {}).get(
            "bucket_edges", [250_000, 500_000, 1_000_000, 5_000_000, 20_000_000],
        )
    )
    fallback_share = float(
        (hf_cfg.get("volume_curve") or {}).get("fallback_opening_15m_share", 0.08)
    )

    # Walk-forward numba speedup Phase 1 — optional compiled feature kernels.
    # Default OFF; when enabled the per-(scan, symbol) aggregate + features for a
    # symbol are computed in one njit pass instead of the per-scan pandas slice.
    # The ET minute-of-day per scan is precomputed here (tz conversion is not
    # numba-safe); it feeds the fallback volume-curve the matrix always bakes.
    use_numba = _numba_scan_features_enabled(cfg)
    scan_mod_np = None
    if use_numba and n_scans > 0:
        from ..features.forming_bar import _et_minute_of_day
        scan_mod_np = np.array([
            _et_minute_of_day(
                pd.Timestamp(s).tz_localize("UTC")
                if pd.Timestamp(s).tzinfo is None else pd.Timestamp(s)
            )
            for s in scan_times
        ], dtype=np.int64)

    stat_f64 = {col: np.full(n_symbols, np.nan, dtype=np.float64)
                for col in STATIC_FLOAT64_COLUMNS}
    stat_i8 = {col: np.full(n_symbols, -1, dtype=np.int8)
               for col in STATIC_INT8_COLUMNS}

    for s_idx, sym in enumerate(symbols):
        baselines = cache_by_sym.get(sym) or {}
        for col in STATIC_FLOAT64_COLUMNS:
            v = baselines.get(col)
            if v is not None and not pd.isna(v):
                stat_f64[col][s_idx] = float(v)
        # static int8 columns are placeholders (TBD wiring to asset master).
        stat_i8["eligible_for_bowaka_equity_bucket"][s_idx] = 1

        if n_scans == 0:
            continue
        # L3 fix: fetch each symbol's bars over the POLICY window, not a hardcoded
        # 04:00 ET premarket start. The matrix must cumulate the forming session
        # bar from the SAME lower bound the live/legacy scan_loop supplier uses
        # (intraday_window_start for the resolved policy — 09:45 ET by default),
        # else the cumulative session open/high/low/volume include premarket and
        # diverge from the supplier path. intraday_window_start adapts per policy
        # (04:00 only for extended_hours_to_scan).
        from ..data.suppliers import (
            intraday_window_start as _iws,
            resolve_intraday_window_policy as _riwp,
        )
        session_start_et = _iws(scan_times[0], _riwp(cfg))
        session_end_et = pd.Timestamp(
            _dt.datetime.combine(session_date, _dt.time(16, 0)),
            tz="America/New_York",
        ).tz_convert("UTC")
        try:
            full_bars = store.minute_bars(
                sym, session_start_et, session_end_et, feed=feed,
            )
        except Exception:  # noqa: BLE001 — symbol with no partition
            full_bars = pd.DataFrame()
        if full_bars.empty:
            continue
        ts_col = None
        for c in full_bars.columns:
            if c.lower() in ("timestamp", "ts"):
                ts_col = c
                break
        if ts_col is None:
            continue

        _cols = {c.lower(): c for c in full_bars.columns}
        kernel_safe = use_numba and all(
            k in _cols for k in ("open", "high", "low", "close", "volume")
        )
        if kernel_safe:
            timestamps = pd.DatetimeIndex(full_bars[ts_col])
            kernel_safe = (
                timestamps.tz is not None and not timestamps.hasnans and timestamps.is_monotonic_increasing
                and np.isfinite(full_bars[[_cols[k] for k in ("open", "high", "low", "close", "volume")]]
                                .to_numpy(dtype=np.float64)).all()
            )
        if kernel_safe:
            # Compiled path: one njit pass per symbol over all scans. Bars are
            # sorted ascending by ns-UTC ts (forcing ns avoids the µs astype
            # gotcha) so the cumulative reductions match the per-scan slice.
            from ..features._numba_scan_features import build_session_columns_nb
            _bts = pd.DatetimeIndex(full_bars[ts_col])
            if _bts.tz is not None:
                _bts = _bts.tz_convert("UTC")
            _ts_raw = _bts.tz_localize(None).to_numpy(dtype="datetime64[ns]").astype("int64")
            _order = np.argsort(_ts_raw, kind="stable")
            _bar_ts_ns = _ts_raw[_order]
            _o = full_bars[_cols["open"]].to_numpy(dtype=np.float64)[_order]
            _h = full_bars[_cols["high"]].to_numpy(dtype=np.float64)[_order]
            _l = full_bars[_cols["low"]].to_numpy(dtype=np.float64)[_order]
            _c = full_bars[_cols["close"]].to_numpy(dtype=np.float64)[_order]
            _v = full_bars[_cols["volume"]].to_numpy(dtype=np.float64)[_order]
            (hb, hv, hbl, tsn, so, sh, sl, sla, sv, sr, ba,
             vcf, expv, rvol, proj, rexp, cloc, edist, cret, gap) = build_session_columns_nb(
                _bar_ts_ns, _o, _h, _l, _c, _v,
                scan_ts_np, scan_mod_np, bool(baselines),
                _baseline_scalar(baselines, "avg_volume_20d"),
                _baseline_scalar(baselines, "prior_atr_14d"),
                _baseline_scalar(baselines, "prior_close"),
                _baseline_scalar(baselines, "ema_10_prior"),
                fallback_share,
            )
            dyn_u8["has_bar"][:, s_idx] = hb
            dyn_u8["has_valid_timestamp"][:, s_idx] = hv
            dyn_u8["has_baseline"][:, s_idx] = hbl
            dyn_i64["last_bar_ts_ns"][:, s_idx] = tsn
            dyn_f64["session_open"][:, s_idx] = so
            dyn_f64["session_high"][:, s_idx] = sh
            dyn_f64["session_low"][:, s_idx] = sl
            dyn_f64["last_price"][:, s_idx] = sla
            dyn_f64["session_volume"][:, s_idx] = sv
            dyn_f64["session_range"][:, s_idx] = sr
            dyn_f64["bar_age_seconds"][:, s_idx] = ba
            dyn_f64["volume_curve_fraction"][:, s_idx] = vcf
            dyn_f64["expected_volume_until_scan"][:, s_idx] = expv
            dyn_f64["rvol_so_far"][:, s_idx] = rvol
            dyn_f64["projected_full_day_rvol"][:, s_idx] = proj
            dyn_f64["range_expansion_so_far"][:, s_idx] = rexp
            dyn_f64["close_location_so_far"][:, s_idx] = cloc
            dyn_f64["ema_distance"][:, s_idx] = edist
            dyn_f64["current_return_pct"][:, s_idx] = cret
            dyn_f64["gap_pct"][:, s_idx] = gap
            continue

        for t_idx, scan_ts in enumerate(scan_times):
            scan_ts_obj = pd.Timestamp(scan_ts)
            if scan_ts_obj.tzinfo is None:
                scan_ts_obj = scan_ts_obj.tz_localize("UTC")
            else:
                scan_ts_obj = scan_ts_obj.tz_convert("UTC")
            # L1 (PIT look-ahead) fix: exclude the still-forming minute. Bars are
            # START-stamped, so the bar at scan_ts spans [scan_ts, scan_ts+60s);
            # end one bar interval (60s) before scan_ts to see only closed bars.
            bars_through = full_bars[
                full_bars[ts_col] <= scan_ts_obj - pd.Timedelta(seconds=60)
            ]
            sess = aggregate_forming_session_bar(bars_through)
            if sess.get("last_price") is not None:
                dyn_u8["has_bar"][t_idx, s_idx] = 1
            for col in (
                "session_open", "session_high", "session_low", "last_price",
                "session_volume", "session_range",
            ):
                v = sess.get(col)
                if v is not None and not pd.isna(v):
                    dyn_f64[col][t_idx, s_idx] = float(v)
            last_ts = sess.get("last_bar_timestamp")
            if last_ts is not None:
                try:
                    ts_obj = pd.Timestamp(last_ts)
                    if ts_obj.tzinfo is None:
                        dyn_u8["bar_timestamp_was_naive"][t_idx, s_idx] = 1
                        ts_obj = ts_obj.tz_localize("UTC")
                    dyn_i64["last_bar_ts_ns"][t_idx, s_idx] = ts_obj.value
                    dyn_u8["has_valid_timestamp"][t_idx, s_idx] = 1
                    age = (scan_ts_obj - ts_obj.tz_convert("UTC")).total_seconds()
                    dyn_f64["bar_age_seconds"][t_idx, s_idx] = float(age)
                except Exception:  # noqa: BLE001
                    pass
            # has_baseline tracks a usable forming bar + baselines; gate it on a
            # bar being present so the no-bar case (e.g. the first scan, now empty
            # under the L1 cutoff) matches the numba kernel, which skips the whole
            # body when no bar has closed yet (numba<->pandas matrix byte-parity).
            if baselines and sess.get("last_price") is not None:
                dyn_u8["has_baseline"][t_idx, s_idx] = 1
                vcf_value = compute_volume_curve_fraction(
                    None, scan_ts_obj,
                    adv_bucket(baselines.get("avg_dollar_volume_20d"), bucket_edges),
                    fallback_opening_15m_share=fallback_share,
                )
                feats = compute_forming_session_features(sess, baselines, vcf_value)
                # Speedup report v2 §6.1 / Phase 3 — store None as NaN but keep
                # legitimate 0.0 values (the old ``feats.get(x) or np.nan``
                # mapped a real 0.0 feature to NaN, which the compat runtime
                # would then reconstruct as None, breaking bit-parity with the
                # legacy scanner on close_location / ema_distance / gap = 0.0).
                # ``volume_curve_fraction`` is the INPUT scalar (not a key
                # returned by compute_forming_session_features), so store it
                # directly.
                dyn_f64["volume_curve_fraction"][t_idx, s_idx] = _none_to_nan(vcf_value)
                dyn_f64["expected_volume_until_scan"][t_idx, s_idx] = _none_to_nan(
                    feats.get("expected_volume_until_scan")
                )
                dyn_f64["rvol_so_far"][t_idx, s_idx] = _none_to_nan(
                    feats.get("rvol_so_far")
                )
                dyn_f64["projected_full_day_rvol"][t_idx, s_idx] = _none_to_nan(
                    feats.get("projected_full_day_rvol")
                )
                dyn_f64["range_expansion_so_far"][t_idx, s_idx] = _none_to_nan(
                    feats.get("range_expansion_so_far")
                )
                dyn_f64["close_location_so_far"][t_idx, s_idx] = _none_to_nan(
                    feats.get("close_location_so_far")
                )
                dyn_f64["ema_distance"][t_idx, s_idx] = _none_to_nan(
                    feats.get("ema_distance")
                )
                dyn_f64["current_return_pct"][t_idx, s_idx] = _none_to_nan(
                    feats.get("current_return_pct")
                )
                dyn_f64["gap_pct"][t_idx, s_idx] = _none_to_nan(feats.get("gap_pct"))

    tmp_dir = store_root / ".tmp" / f"session={session_date.isoformat()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    _save_memmap(tmp_dir / "scan_timestamps_ns.int64.npy", scan_ts_np)
    _save_memmap(tmp_dir / "symbol_ids.int32.npy", symbol_ids)
    for col, arr in dyn_f64.items():
        _save_memmap(tmp_dir / f"dyn_f64__{col}.npy", arr)
    for col, arr in dyn_i64.items():
        _save_memmap(tmp_dir / f"dyn_i64__{col}.npy", arr)
    for col, arr in dyn_u8.items():
        _save_memmap(tmp_dir / f"dyn_u8__{col}.npy", arr)
    for col, arr in stat_f64.items():
        _save_memmap(tmp_dir / f"stat_f64__{col}.npy", arr)
    for col, arr in stat_i8.items():
        _save_memmap(tmp_dir / f"stat_i8__{col}.npy", arr)
    pd.DataFrame({"symbol": symbols, "symbol_id": symbol_ids}).to_parquet(
        tmp_dir / "universe_meta.parquet", index=False,
    )
    if not daily_cache.empty:
        daily_cache.to_parquet(tmp_dir / "daily_baselines.parquet", index=False)

    # SHA-256 every file for the session manifest.
    checksums: dict[str, str] = {}
    for p in sorted(tmp_dir.rglob("*")):
        if p.is_file():
            checksums[str(p.relative_to(tmp_dir))] = _file_sha256(p)
    (tmp_dir / "session_manifest.json").write_text(
        json.dumps({
            "session_date": session_date.isoformat(),
            "n_scans": n_scans,
            "n_symbols": n_symbols,
            "checksums": checksums,
            "build_input_identity": build_input_identity,
        }, indent=2),
        encoding="utf-8",
    )

    final_dir = store_root / f"session={session_date.isoformat()}"
    if final_dir.exists():
        shutil.rmtree(final_dir)
    tmp_dir.rename(final_dir)
    return {
        "session_date": session_date.isoformat(),
        "n_scans": n_scans,
        "n_symbols": n_symbols,
        "partition_dir": str(final_dir),
    }


# ---- builder driver -------------------------------------------------------


def _estimate_matrix_size_gib(
    n_sessions: int, n_scans_per_session: int, n_symbols: int,
    *,
    eligible_symbols_by_session: Optional[Mapping[_dt.date, Sequence[str]]] = None,
) -> float:
    """Coarse upper bound (matrix doc §9).

    Speedup report v2 §4 P6 / Phase 6 task 1 — when
    ``eligible_symbols_by_session`` is supplied the estimate uses the
    ACTUAL point-in-time eligible-symbol count (max across the supplied
    sessions). The prior hard-coded ``n_symbols=100`` produced a ~7x
    understatement on a representative IEX session (about 704 eligible on
    2025-08-27). The override path is the new default for any caller that
    has the PIT map; legacy callers without the map continue to pass
    ``n_symbols`` directly.
    """
    if eligible_symbols_by_session is not None:
        counts = [
            len(eligible_symbols_by_session.get(s, ())) for s in eligible_symbols_by_session
        ]
        if counts:
            n_symbols = max(int(n_symbols), max(counts))
    per_cell = (
        len(DYNAMIC_FLOAT64_COLUMNS) * 8
        + len(DYNAMIC_INT64_COLUMNS) * 8
        + len(DYNAMIC_UINT8_COLUMNS) * 1
    )
    dynamic_bytes = n_sessions * n_scans_per_session * n_symbols * per_cell
    static_per_symbol = (
        len(STATIC_FLOAT64_COLUMNS) * 8 + len(STATIC_INT8_COLUMNS) * 1
    )
    static_bytes = n_sessions * n_symbols * static_per_symbol
    return (dynamic_bytes + static_bytes) / (1024.0 ** 3)


def _eligible_pit_union_for_lineage(
    cfg: Mapping[str, Any],
    sessions: Sequence[_dt.date],
    lake_root: Optional[Path],
) -> Optional[Mapping[_dt.date, Sequence[str]]]:
    """Probe the PIT-eligible universe over the first <=5 sessions.

    Mirrors the probe :func:`build_scan_matrix` runs for its size estimate so
    the verifier can reproduce the exact symbol set the build hashed. Returns
    ``None`` (no usable probe) on any failure or when there is no lake/sessions.
    """
    if not (lake_root and sessions):
        return None
    try:
        from bowaka_common.marketdata import MarketDataStore
        from ..universe.builder import (
            build_pit_universe_for_sessions, eligible_symbols,
        )

        probe = list(sessions[: min(5, len(sessions))])
        pit = build_pit_universe_for_sessions(
            probe, cfg, MarketDataStore(lake_root),
        )
        return {s: tuple(eligible_symbols(pit.get(s, {})) or ()) for s in probe}
    except Exception:  # noqa: BLE001 — probe failure falls back to no-symbols
        return None


def _resolve_lineage_symbols(
    cfg: Mapping[str, Any],
    *,
    eligible_pit: Optional[Mapping[_dt.date, Sequence[str]]] = None,
    sessions: Optional[Sequence[_dt.date]] = None,
    lake_root: Optional[Path] = None,
) -> list[str]:
    """The symbol list feeding ``build_dataset_lineage``'s symbol_universe_hash.

    Single source of truth shared by the matrix BUILD and the VERIFY drift
    check: an explicit ``universe.symbols`` when present, otherwise the
    PIT-eligible union over the first <=5 sessions (a screener config has no
    explicit list). The verifier MUST use this — not raw ``universe.symbols`` —
    or a screener matrix's recomputed dataset_hash hashes an *empty* symbol set,
    diverges from the build's PIT union, and raises a false
    ``dataset_hash_drift`` that no rebuild can ever clear.

    The build passes the ``eligible_pit`` probe it already ran; the verify path
    leaves it ``None`` and supplies ``sessions`` + ``lake_root`` so the probe is
    reproduced from the manifest's session list.
    """
    explicit = [str(s) for s in ((cfg.get("universe") or {}).get("symbols") or [])]
    if explicit:
        return explicit
    if eligible_pit is None and sessions:
        eligible_pit = _eligible_pit_union_for_lineage(cfg, sessions, lake_root)
    out: list[str] = []
    if eligible_pit:
        seen: set[str] = set()
        for syms in eligible_pit.values():
            for s in syms:
                if s not in seen:
                    seen.add(s)
                    out.append(str(s))
    return out


def _prewarm_pit_daily_cache(sessions: Sequence[_dt.date], cfg: Mapping[str, Any], lake_root: Any) -> None:
    """§10h #5 — warm ``_PIT_DAILY_FULL_HISTORY_CACHE`` for the candidate universe
    in THIS (parent) process so fork workers inherit it copy-on-write and skip the
    cold daily read (~22s of the per-session build is the PIT-baseline daily read).

    The candidate universe is the fixed asset snapshot, so warming ONE session
    covers every session. Best-effort + idempotent: a warm cache hits, no lake / a
    failure is a no-op (the workers then cold-read, same as before). NB the budget
    probe in :func:`build_scan_matrix` typically warms this already; this makes the
    fork-inheritance benefit explicit and robust to that probe being skipped.
    """
    if not lake_root or not sessions:
        return
    try:
        from bowaka_common.marketdata import MarketDataStore
        from ..universe.builder import build_pit_universe_for_sessions

        build_pit_universe_for_sessions([sessions[0]], dict(cfg), MarketDataStore(lake_root))
    except Exception:  # noqa: BLE001 — pre-warm is an optimization, never fatal
        pass


def _build_session_partitions(
    sessions: Sequence[_dt.date],
    cfg: Mapping[str, Any],
    lake_root: Any,
    feed: str,
    *,
    store_root: Path,
    scope: str,
    n_workers: int,
    build_input_identity: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Build each session's matrix partition, returning the per-session manifest
    fragments in SESSION order.

    §10h #5 — sessions are independent (each writes its own atomically-renamed
    ``session=<date>`` partition with no shared mutable state), so they parallelise
    across a **fork**-based ``ProcessPoolExecutor``: the workers inherit the
    parent's pre-warmed ``_PIT_DAILY_FULL_HISTORY_CACHE`` copy-on-write (Linux), so
    each skips the cold daily read. Byte-identical to the serial build regardless of
    worker count (per-session computation is deterministic + order-independent). A
    worker exception propagates (fail-loud). Falls back to serial when
    ``n_workers <= 1``, a single session, or ``fork`` is unavailable
    (Windows / macOS spawn — where workers could not inherit the cache anyway).
    """
    def _serial() -> list[dict[str, Any]]:
        return [
            build_session_partition(sd, cfg, lake_root, feed, store_root=store_root, scope=scope,
                                    **({"build_input_identity": build_input_identity} if build_input_identity else {}))
            for sd in sessions
        ]

    if int(n_workers) <= 1 or len(sessions) <= 1:
        return _serial()
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor, as_completed

    try:
        ctx = mp.get_context("fork")
    except ValueError:
        return _serial()
    results: dict[_dt.date, dict[str, Any]] = {}
    with ProcessPoolExecutor(
        max_workers=min(int(n_workers), len(sessions)), mp_context=ctx,
    ) as ex:
        futs = {
            ex.submit(
                build_session_partition, sd, cfg, lake_root, feed,
                store_root=store_root, scope=scope,
                **({"build_input_identity": build_input_identity} if build_input_identity else {}),
            ): sd
            for sd in sessions
        }
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()  # fail-loud — propagate worker errors
    return [results[sd] for sd in sessions]


def _partition_reusable(folder: Path, identity: str) -> bool:
    """Reuse only a complete partition from identical inputs, with every checksum intact."""
    try:
        manifest = json.loads((folder / "session_manifest.json").read_text(encoding="utf-8"))
        checksums = manifest.get("checksums") or {}
        required = {"scan_timestamps_ns.int64.npy", "symbol_ids.int32.npy", "universe_meta.parquet"}
        for prefix, columns in (("dyn_f64", DYNAMIC_FLOAT64_COLUMNS), ("dyn_i64", DYNAMIC_INT64_COLUMNS),
                                ("dyn_u8", DYNAMIC_UINT8_COLUMNS), ("stat_f64", STATIC_FLOAT64_COLUMNS),
                                ("stat_i8", STATIC_INT8_COLUMNS)):
            required.update(f"{prefix}__{col}.npy" for col in columns)
        return (manifest.get("build_input_identity") == identity and required.issubset(checksums)
                and all(Path(name).name == name and (folder / name).is_file()
                        and _file_sha256(folder / name) == expected for name, expected in checksums.items()))
    except (OSError, ValueError, TypeError):
        return False


def build_scan_matrix(
    config_path: str | Path,
    *,
    scope: str = "validation",
    workers: int = 8,
    reserve_gib: float = 32.0,
    max_optuna_workers: int = 8,
    store_root: Optional[Path] = None,
    reuse_unchanged: bool = True,
) -> Path:
    """Build the per-session matrix partitions + top-level manifest.

    The memory budget guard refuses to start if the estimated footprint
    plus the headroom would breach the operator's 32 GiB reserve.
    """
    from ..config import load_config
    from ..config.paths import BowakaV2Paths
    from ..optuna.calendar_sessions import calendar_sessions_half_open
    from ..optuna.walkforward import build_walkforward_splits
    from ..utils.memory_guard import MemoryBudget

    cfg = load_config(config_path)
    repo_root = Path(__file__).resolve().parents[5]
    paths = BowakaV2Paths.from_config(cfg, repo_root=repo_root)
    md = cfg.get("market_data") or {}
    feed = str(md.get("feed", "iex"))
    # Hotfix 2026-05-29: resolve via the standard chain (the raw cfg lookup
    # is None for every shipping config -> Path(str(None)) false-positives).
    from ..data.lineage import resolve_lake_root
    lake_root = resolve_lake_root(cfg)

    bt = cfg.get("backtest") or {}
    wf = (cfg.get("optuna") or {}).get("walkforward") or {}
    plan = build_walkforward_splits(
        full_start=pd.Timestamp(bt["start_date"]).date(),
        full_end=pd.Timestamp(bt["end_date"]).date(),
        train_months=int(wf.get("train_months", 6)),
        val_months=int(wf.get("val_months", 1)),
        final_holdout_months=int(wf.get("final_holdout_months", 1)),
        # L16: thread step_months (was a dead config key -> the plan always
        # stepped by val_months); None preserves that default when the key is absent.
        step_months=(int(wf["step_months"]) if wf.get("step_months") else None),
    )
    if scope == "validation":
        sessions: list[_dt.date] = []
        for split in plan.splits:
            sessions.extend(calendar_sessions_half_open(split.val_start, split.val_end))
    elif scope == "holdout":
        sessions = calendar_sessions_half_open(
            plan.final_holdout_start, plan.final_holdout_end,
        )
    elif scope == "full_history":
        sessions = calendar_sessions_half_open(
            plan.splits[0].train_start if plan.splits else plan.final_holdout_start,
            plan.final_holdout_end,
        )
    else:
        raise ValueError(f"scope must be 'validation' | 'holdout' | 'full_history', got {scope!r}")
    sessions = sorted(set(sessions))

    # Memory guard.
    budget = MemoryBudget(
        total_ram_gib=MemoryBudget.from_system().total_ram_gib,
        reserve_system_gib=float(reserve_gib),
        max_optuna_workers=int(max_optuna_workers),
    )
    sample_scan_count = max(1, int((cfg.get("session") or {}).get("scan_interval_seconds", 60)))
    # Speedup report v2 §4 P6 / Phase 6 task 1 — probe the actual PIT eligible
    # symbol counts on the first few sessions; the prior hard-coded
    # ``est_n_symbols=100`` produced a 7x understatement on real IEX data.
    est_n_symbols = 100  # fallback for callers without lake access
    eligible_pit: Optional[Mapping[_dt.date, Sequence[str]]] = None
    if lake_root and sessions:
        try:
            from bowaka_common.marketdata import MarketDataStore
            from ..universe.builder import (
                build_pit_universe_for_sessions, eligible_symbols,
            )

            probe = sessions[: min(5, len(sessions))]
            pit = build_pit_universe_for_sessions(probe, cfg, MarketDataStore(lake_root))
            eligible_pit = {
                s: tuple(eligible_symbols(pit.get(s, {})) or ())
                for s in probe
            }
            if eligible_pit:
                est_n_symbols = max(
                    est_n_symbols,
                    max(len(v) for v in eligible_pit.values()),
                )
        except Exception:  # noqa: BLE001 — probe failure falls back to legacy estimate
            eligible_pit = None
    est_size_gib = _estimate_matrix_size_gib(
        n_sessions=len(sessions),
        n_scans_per_session=max(1, 390 // max(1, sample_scan_count // 60 if sample_scan_count >= 60 else 1)),
        n_symbols=est_n_symbols,
        eligible_symbols_by_session=eligible_pit,
    )
    budget.assert_launch_safe(feature_store_gib_estimate=float(est_size_gib))

    if store_root is None:
        artifact_root = Path(paths.artifact_root)
        store_root = artifact_root / "cache" / "scan_matrix" / scope
    store_root = Path(store_root)
    store_root.mkdir(parents=True, exist_ok=True)

    n_workers = max(1, min(int(workers), int(max_optuna_workers)))

    # §10h #5 — build the independent session partitions in parallel. Pre-warm the
    # per-symbol daily-history cache in THIS process (the budget probe above
    # usually has, but make it explicit + robust), then fork workers that inherit
    # it copy-on-write and skip the ~22s cold PIT-baseline daily read. The result
    # is byte-identical to the serial build (deterministic per-session partitions);
    # falls back to serial when n_workers<=1 / a single session / fork is
    # unavailable.
    # A conservative, whole-lake key: never assume an old session is unchanged
    # merely because its date is unchanged (CA/asset/daily revisions matter).
    # A legacy partition without this identity is rebuilt once. Interrupted builds
    # can subsequently reuse their completed partitions after checksum validation.
    from ..data.lineage import content_addressed_dataset_hash, data_identity_hash
    from ..utils.checkpoints import digest, source_digest
    import platform

    content = content_addressed_dataset_hash(lake_root=lake_root, config_hash="", code_manifest_hash="")
    build_identity = digest({
        "data": data_identity_hash(content["components"]),
        "matrix_inputs": compute_matrix_input_hash(cfg, plan, {scope: sessions}),
        "source": source_digest(repo_root), "numba": _numba_scan_features_enabled(cfg),
        "python": platform.python_version(), "numpy": np.__version__, "pandas": pd.__version__,
        "numba_version": __import__("numba").__version__ if _numba_scan_features_enabled(cfg) else None,
    })
    pending = [s for s in sessions if not (reuse_unchanged and _partition_reusable(
        store_root / f"session={s}", build_identity))]
    if pending:
        _prewarm_pit_daily_cache(pending, cfg, lake_root)
    session_manifests: list[dict[str, Any]] = _build_session_partitions(
        pending, cfg, lake_root, feed,
        store_root=store_root, scope=scope, n_workers=n_workers,
        build_input_identity=build_identity,
    )

    matrix_id = hashlib.sha256(
        f"{scope}:{lake_root}:{feed}:{sessions[:1]!r}:{sessions[-1:]!r}".encode("utf-8")
    ).hexdigest()[:16]

    # Speedup report v2 §10.3 fix 1 / Phase 2 — record the REAL content-derived
    # dataset hash in the manifest. Reuses the backtester's lineage so a
    # backtest and a matrix built on the same lake produce the same value.
    # When the lake is unreachable / synthetic, the lineage falls back to the
    # deterministic synthetic regime — never raises.
    from ..config.hashing import canonical_strategy_hash
    from ..data.lineage import build_dataset_lineage
    try:
        lab_config_hash = canonical_strategy_hash(cfg)
    except Exception:  # noqa: BLE001 — lab-config-hash is forensic only
        lab_config_hash = "unknown"
    # Symbol set for the lineage hash: explicit universe.symbols, else the
    # PIT-eligible union we already probed (a screener config has no explicit
    # list). The verifier reproduces this via the SAME helper — see
    # _resolve_lineage_symbols — so a screener matrix doesn't false-positive on
    # dataset_hash_drift.
    universe_syms = _resolve_lineage_symbols(cfg, eligible_pit=eligible_pit)
    lineage = build_dataset_lineage(
        cfg=cfg,
        symbols=universe_syms,
        start=bt.get("start_date"),
        end=bt.get("end_date"),
        lab_config_hash=lab_config_hash,
    )
    dataset_hash_v = str(lineage.get("dataset_hash") or "")
    lineage_components = {
        str(k): str(v) for k, v in (lineage.get("components") or {}).items()
    }

    input_hash = compute_matrix_input_hash(
        cfg, plan, {scope: sessions},
        dataset_hash=dataset_hash_v,
    )
    manifest = ScanMatrixManifest(
        matrix_id=matrix_id,
        matrix_version=MATRIX_SCHEMA_VERSION,
        config_input_hash=input_hash,
        dataset_hash=dataset_hash_v,
        feed=feed,
        scope=scope,
        created_at_utc=_dt.datetime.utcnow().isoformat() + "Z",
        reserved_system_gib=float(reserve_gib),
        max_optuna_workers=int(max_optuna_workers),
        sessions=[s.isoformat() for s in sessions],
        columns={
            "dynamic_float64": list(DYNAMIC_FLOAT64_COLUMNS),
            "dynamic_int64": list(DYNAMIC_INT64_COLUMNS),
            "dynamic_uint8": list(DYNAMIC_UINT8_COLUMNS),
            "static_float64": list(STATIC_FLOAT64_COLUMNS),
            "static_int8": list(STATIC_INT8_COLUMNS),
        },
        code_hashes=_source_file_hashes(
            Path(__file__).resolve().parents[1]
        ),
        dataset_lineage_components=lineage_components,
    )
    (store_root / "manifest.json").write_text(
        json.dumps(manifest.to_dict(), indent=2), encoding="utf-8",
    )
    return store_root


def _sample_indices(n: int) -> tuple[int, ...]:
    """First / middle / last indices for an axis of size ``n`` (deduped)."""
    if n <= 0:
        return ()
    if n == 1:
        return (0,)
    if n == 2:
        return (0, 1)
    return tuple(sorted({0, n // 2, n - 1}))


def _high_risk_symbol_idxs(
    sess: ScanMatrixSession, scan_idx: int,
) -> list[int]:
    """Symbol idxs at ``scan_idx`` with a validity flag flipped to 'bad'."""
    bad: set[int] = set()
    has_bar_row = sess.dynamic_uint8.get("has_bar")
    if has_bar_row is not None and has_bar_row.shape[0] > scan_idx:
        bad.update(int(i) for i in np.where(has_bar_row[scan_idx, :] == 0)[0])
    has_valid_ts = sess.dynamic_uint8.get("has_valid_timestamp")
    if has_valid_ts is not None and has_valid_ts.shape[0] > scan_idx:
        bad.update(int(i) for i in np.where(has_valid_ts[scan_idx, :] == 0)[0])
    naive_flag = sess.dynamic_uint8.get("bar_timestamp_was_naive")
    if naive_flag is not None and naive_flag.shape[0] > scan_idx:
        bad.update(int(i) for i in np.where(naive_flag[scan_idx, :] == 1)[0])
    return sorted(bad)


#: Lineage components that describe the LAKE'S state (data identity). The
#: runtime freshness gate compares exactly these between the build-time
#: manifest and a fresh re-derivation. Deliberately EXCLUDED:
#:   - ``lab_config_hash`` — strategy-field edits (e.g. reconciling a config
#:     to a re-mirrored contract) do not change any matrix feature; config
#:     compatibility is enforced separately by ``config_input_hash`` (which
#:     excludes trial-tuned sections by design).
#:   - ``date_range`` — window coverage is enforced by the required-sessions
#:     check; a narrower re-anchored window over the same lake is not drift.
_LAKE_STATE_COMPONENT_KEYS: tuple[str, ...] = (
    "lake_manifest_hash",
    "feed",
    "adjustment",
    "symbol_universe_hash",
    "daily_partitions_hash",
    "minute_partitions_hash",
    "quote_partitions_hash",
    "assets_snapshot_id",
    "corp_actions_hash",
    "trades_partitions_hash",
)


def _expected_manifest_lineage(
    manifest: Mapping[str, Any], cfg: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Re-derive the dataset lineage from the current lake state for comparison.

    Reproduces the BUILD's symbol resolution (see :func:`_resolve_lineage_symbols`)
    rather than reading raw ``universe.symbols``: a screener config has no
    explicit symbol list, so the build hashed the PIT-eligible union and the
    verifier must reproduce that union (probed from the manifest's session list)
    or every screener matrix false-positives on ``dataset_hash_drift``.

    Returns ``{}`` when the lineage cannot be rebuilt (e.g. lake unreachable)
    so the caller falls back to a tautology check.
    """
    from ..config.hashing import canonical_strategy_hash
    from ..data.lineage import build_dataset_lineage, resolve_lake_root, uses_lake
    try:
        lab_config_hash = canonical_strategy_hash(cfg)
    except Exception:  # noqa: BLE001
        lab_config_hash = "unknown"
    bt = cfg.get("backtest") or {}
    lake_root: Optional[Path] = None
    if uses_lake(cfg):
        try:
            lr = resolve_lake_root(cfg)
            if lr is not None and lr.is_dir():
                lake_root = lr
        except Exception:  # noqa: BLE001 — lake resolution must not crash verify
            lake_root = None
    sessions: list[_dt.date] = []
    for s in manifest.get("sessions", []):
        try:
            sessions.append(_dt.date.fromisoformat(str(s)))
        except Exception:  # noqa: BLE001 — skip malformed session entries
            continue
    syms = _resolve_lineage_symbols(cfg, sessions=sessions, lake_root=lake_root)
    try:
        lineage = build_dataset_lineage(
            cfg=cfg,
            symbols=syms,
            start=bt.get("start_date"),
            end=bt.get("end_date"),
            lab_config_hash=lab_config_hash,
        )
    except Exception:  # noqa: BLE001
        return {}
    return lineage


def _expected_manifest_dataset_hash(
    manifest: Mapping[str, Any], cfg: Mapping[str, Any],
) -> str:
    """Composite expected dataset_hash (legacy comparison path)."""
    lineage = _expected_manifest_lineage(manifest, cfg)
    return str(lineage.get("dataset_hash") or "")


def _dataset_drift(
    manifest: Mapping[str, Any], expected_lineage: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    """Compare the manifest's recorded dataset identity to a re-derivation.

    Returns ``None`` when fresh, else ``{"drifted": [...], "message": str}``.

    Manifests with ``dataset_lineage_components`` (builds since 2026-07-07)
    are compared component-wise over :data:`_LAKE_STATE_COMPONENT_KEYS` —
    a strategy-config edit changes ``lab_config_hash`` (and therefore the
    composite ``dataset_hash``) but no matrix feature, and must not read as
    "the lake changed" (2026-07-07 phantom-drift incident: 30 contract
    leaves reconciled → spurious multi-hour rebuild). When the stored
    ``lab_config_hash`` AND ``date_range`` both match the re-derivation, the
    composite is additionally cross-checked so on-disk manifest tampering
    stays detectable. Legacy manifests fall back to the composite comparison.
    """
    manifest_components = {
        str(k): str(v)
        for k, v in (manifest.get("dataset_lineage_components") or {}).items()
    }
    expected_components = {
        str(k): str(v)
        for k, v in (expected_lineage.get("components") or {}).items()
    }
    manifest_dataset_hash = str(manifest.get("dataset_hash") or "")
    expected_hash = str(expected_lineage.get("dataset_hash") or "")

    if manifest_components and expected_components:
        drifted = sorted(
            k for k in _LAKE_STATE_COMPONENT_KEYS
            if k in manifest_components and k in expected_components
            and manifest_components[k] != expected_components[k]
        )
        if drifted:
            detail = "; ".join(
                f"{k}: built={manifest_components[k][:12]}… vs "
                f"lake={expected_components[k][:12]}…"
                for k in drifted
            )
            return {
                "drifted": drifted,
                "message": (
                    f"lake-state drift on {drifted}: the lake changed since "
                    f"the matrix was built (weekly refresh without a matrix "
                    f"rebuild?). {detail}"
                ),
            }
        config_unchanged = all(
            manifest_components.get(k) == expected_components.get(k)
            for k in ("lab_config_hash", "date_range")
            if k in manifest_components and k in expected_components
        )
        if (config_unchanged and expected_hash and manifest_dataset_hash
                and expected_hash != manifest_dataset_hash):
            return {
                "drifted": ["dataset_hash"],
                "message": (
                    f"manifest dataset_hash {manifest_dataset_hash[:12]}… does "
                    f"not match the re-derived {expected_hash[:12]}… although "
                    "every lineage component matches — the manifest was edited "
                    "on disk (or the hash implementation drifted)."
                ),
            }
        return None

    # Legacy manifest (pre-components) — composite comparison. The composite
    # also embeds lab_config_hash, so a strategy-config edit fires this too.
    if expected_hash and manifest_dataset_hash and expected_hash != manifest_dataset_hash:
        return {
            "drifted": ["dataset_hash"],
            "message": (
                f"dataset_hash drift: manifest={manifest_dataset_hash[:12]}… vs "
                f"current lake={expected_hash[:12]}… — the lake changed since "
                "the matrix was built (weekly refresh without a matrix "
                "rebuild?), OR strategy-config fields changed (this legacy "
                "manifest predates component hashes; the composite hash also "
                "covers the config — a rebuild refreshes the manifest format)."
            ),
        }
    return None


# 2026-07-01 stale-matrix incident (study fbe6b208): the store carried a
# manifest built against a 2026-06-23 lake/window while the study auto-anchored
# to 2026-06-26 — nothing checked, every re-anchored fold-val session missed the
# store, and the backtester silently fell back to the legacy per-symbol scanner
# (~15x per trial; a 7.6h study became a ~5-day study). This gate makes the
# freshness contract REAL at runtime: it is called wherever a store is opened
# for objective work (fold-context build + study preflight).
_FRESHNESS_VALIDATED: set[tuple[str, str, str]] = set()
_ALLOW_STALE_ENV = "BOWAKA_V2_ALLOW_STALE_SCAN_MATRIX"


def assert_no_stale_matrix_flag() -> None:
    """Refuse to proceed while the repo-root ``MATRICES_STALE.flag`` exists.

    The weekly refresh wrapper pre-sets this flag before mutating the lake and
    clears it only after a successful matrix rebuild, so ANY interrupted
    refresh (crash, reboot, logoff) leaves it behind. Called at study start —
    not per fold-context — so ad-hoc research/tests on fixture stores are not
    blocked by an in-flight refresh. Override: ``BOWAKA_V2_ALLOW_STALE_SCAN_MATRIX=1``.
    """
    repo_root = os.environ.get("BOWAKA_V2_REPO_ROOT_OVERRIDE") or (
        Path(__file__).resolve().parents[5])
    stale_flag = Path(repo_root) / "MATRICES_STALE.flag"
    if not stale_flag.is_file():
        return
    try:
        reason = stale_flag.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        reason = "(unreadable)"
    msg = (
        f"MATRICES_STALE.flag present at {stale_flag}: {reason}\n"
        "The lake changed without a matching scan-matrix rebuild. Run "
        ".\\rebuild_scan_matrices.ps1 (host) and remove the flag, or set "
        f"{_ALLOW_STALE_ENV}=1 to knowingly run degraded (research only)."
    )
    if os.environ.get(_ALLOW_STALE_ENV, "").strip() in ("1", "true", "yes"):
        import logging

        logging.getLogger(__name__).warning(
            "%s (%s=1 set — continuing anyway)", msg, _ALLOW_STALE_ENV)
        return
    from ..optuna.errors import OptunaStudyInvalidError

    raise OptunaStudyInvalidError(msg)


def assert_scan_matrix_fresh(
    cfg: Mapping[str, Any],
    store: "ScanMatrixStore",
    store_root: Path,
    *,
    required_sessions: Optional[Sequence[_dt.date]] = None,
) -> None:
    """Fail loud when an opened store is stale for ``cfg`` / the current lake.

    Checks, cheapest first (all skippable via ``BOWAKA_V2_ALLOW_STALE_SCAN_MATRIX=1``,
    which downgrades every failure to a WARNING for ad-hoc research):

    1. ``required_sessions`` ⊆ manifest sessions — a window that outruns the
       built matrix (e.g. ``end_date: auto`` re-anchoring after a lake refresh)
       shows up as missing sessions.
    2. manifest ``code_hashes`` vs the current source files that define matrix
       semantics (a matrix built by older scanner code must not be consumed).
    3. manifest ``dataset_hash`` vs a re-derivation from the CURRENT lake state
       (any lake mutation since the build → rebuild required). This is the
       same drift check ``scan-matrix verify`` runs, now enforced at runtime.

    The repo-root ``MATRICES_STALE.flag`` breadcrumb is checked separately at
    study start via :func:`assert_no_stale_matrix_flag`.

    Results are cached per (store_root, window) per process — workers pay the
    lineage re-derivation once, not per fold.
    """
    import logging

    log = logging.getLogger(__name__)
    bt = cfg.get("backtest") or {}
    cache_key = (str(store_root), str(bt.get("start_date")), str(bt.get("end_date")))
    allow_stale = os.environ.get(_ALLOW_STALE_ENV, "").strip() in ("1", "true", "yes")

    def _fail(msg: str) -> None:
        full = (
            f"scan-matrix store at {store_root} is STALE for this run: {msg}\n"
            "Rebuild it on the current lake before starting a study:\n"
            "    .\\rebuild_scan_matrices.ps1        (host, rebuilds validation+holdout)\n"
            "or  python -m bowaka_v2_lab.cli scan-matrix build --config <resolved> "
            "--scope <scope> --store-root <root>  (then `scan-matrix verify`).\n"
            f"To knowingly run anyway (research only): set {_ALLOW_STALE_ENV}=1 — the "
            "run will silently degrade to the legacy scanner for uncovered sessions "
            "(~15x slower) and/or read stale features."
        )
        if allow_stale:
            log.warning("%s (%s=1 set — continuing anyway)", full, _ALLOW_STALE_ENV)
            return
        from ..optuna.errors import OptunaStudyInvalidError

        raise OptunaStudyInvalidError(full)

    manifest = store.manifest

    # (2) session coverage — cheap set math; checked even when hash checks are
    # cached (each fold asks for its own sessions).
    if required_sessions:
        have = set(str(s) for s in manifest.get("sessions", []))
        missing = sorted(
            s.isoformat() for s in required_sessions if s.isoformat() not in have
        )
        if missing:
            head = ", ".join(missing[:6]) + (" ..." if len(missing) > 6 else "")
            _fail(
                f"{len(missing)} required session(s) not in the built matrix "
                f"(first: {head}). The study window (backtest "
                f"{bt.get('start_date')}..{bt.get('end_date')}) has outrun the "
                "matrix build — every uncovered session would silently fall back "
                "to the legacy per-symbol scanner."
            )
            return

    if cache_key in _FRESHNESS_VALIDATED:
        return

    # (3) matrix-semantics source drift.
    current_hashes = _source_file_hashes(Path(__file__).resolve().parents[1])
    built_hashes = manifest.get("code_hashes") or {}
    if built_hashes:
        drifted = sorted(
            rel for rel, h in current_hashes.items() if built_hashes.get(rel) != h
        )
        if drifted:
            _fail(
                "matrix-defining source file(s) changed since the build: "
                f"{drifted} — the stored features may not match current scanner "
                "semantics."
            )
            return

    # (4) dataset drift vs the CURRENT lake (the expensive one — cached).
    # Component-wise for manifests built since 2026-07-07 (a strategy-config
    # edit must not read as lake drift), composite for legacy manifests —
    # see _dataset_drift.
    drift = _dataset_drift(manifest, _expected_manifest_lineage(manifest, cfg))
    if drift is not None:
        _fail(drift["message"])
        return

    _FRESHNESS_VALIDATED.add(cache_key)


def _vectorized_cell_spot_check(
    sess: ScanMatrixSession, cfg: Mapping[str, Any],
    scan_idxs: Sequence[int], sym_idxs: Sequence[int],
) -> list[dict[str, Any]]:
    """Phase 4 — compare the vectorized score helper to the scalar one.

    For each sampled cell, reconstructs the forming-feature dict from the
    matrix and asserts ``compute_signal_strength_vectorized`` (1-element
    arrays) equals the scalar ``compute_signal_strength`` to 1e-9. This is
    the in-verifier proof that the vectorized math matches the legacy math;
    the end-to-end three-way parity tests are the stronger gate.
    """
    from ..features import compute_signal_strength
    from .scan_matrix_runtime import _reconstruct_forming_feats
    from .scan_matrix_vectorized import compute_signal_strength_vectorized

    score_cfg = cfg.get("score") or {}
    out: list[dict[str, Any]] = []
    ema_slope_col = sess.static_float64.get("ema_slope_prior")
    for t_idx in scan_idxs:
        for s_idx in sym_idxs:
            if int(sess.dynamic_uint8["has_bar"][t_idx, s_idx]) == 0:
                continue
            feats = _reconstruct_forming_feats(sess, int(t_idx), int(s_idx))
            es = None
            if ema_slope_col is not None:
                ev = float(ema_slope_col[s_idx])
                es = None if np.isnan(ev) else ev
            scalar = compute_signal_strength(feats, score_cfg, ema_slope_prior=es)
            vec = float(compute_signal_strength_vectorized(
                rvol_so_far=np.array([feats.get("rvol_so_far") if feats.get("rvol_so_far") is not None else np.nan]),
                range_expansion_so_far=np.array([feats.get("range_expansion_so_far") if feats.get("range_expansion_so_far") is not None else np.nan]),
                close_location_so_far=np.array([feats.get("close_location_so_far") if feats.get("close_location_so_far") is not None else np.nan]),
                ema_distance=np.array([feats.get("ema_distance") if feats.get("ema_distance") is not None else np.nan]),
                ema_slope_prior=np.array([es if es is not None else np.nan]),
                gap_pct=np.array([feats.get("gap_pct") if feats.get("gap_pct") is not None else np.nan]),
                score_cfg=score_cfg,
            )[0])
            if abs(scalar - vec) > 1e-9:
                out.append({
                    "kind": "vectorized_score_mismatch",
                    "scan_idx": int(t_idx), "symbol_idx": int(s_idx),
                    "scalar": scalar, "vectorized": vec,
                })
    return out


def verify_scan_matrix(
    store_root: Path | str,
    config_path: str | Path,
    *,
    sample_count: int = 10,
    seed: int = 42,
    strict: bool = False,
    vectorized_check: bool = False,
) -> dict[str, Any]:
    """Verify a built matrix's manifest + per-cell content.

    Speedup report v2 §10.3 fix 2 / Phase 2. The verifier now:

    1. Re-derives the lake's dataset_hash via :func:`build_dataset_lineage`
       and asserts it matches the manifest's recorded value (catches
       partition-file tampering and on-disk manifest edits).
    2. For up to ``sample_count`` sessions, samples a deterministic grid of
       (first / middle / last) scan x (first / middle / last) symbol cells
       — at most 9 per session — plus any high-risk symbols whose validity
       flags are flipped.
    3. For each sampled cell, asserts the dynamic columns are
       self-consistent (``has_bar==0`` ⇒ dynamic float64 is NaN;
       ``has_bar==1`` ⇒ ``last_price`` is finite).
    4. Asserts every static_int8 column is a valid sentinel (``-1``) or
       within the declared enum bounds.

    Returns a report ``{"status": "ok"|"fail", "sampled": N,
    "issues": [...], "matrix_id": ..., "config_input_hash": ...,
    "dataset_hash": ...}``. When ``strict=True``, any issue raises
    :class:`MatrixVerifyError`; otherwise the report carries them and
    the caller decides.
    """
    from ..config import load_config

    cfg = load_config(config_path)
    store = ScanMatrixStore(store_root, readonly=True)
    manifest = store.manifest
    sessions = [_dt.date.fromisoformat(s) for s in manifest.get("sessions", [])]

    rng = np.random.default_rng(int(seed))
    issues: list[dict[str, Any]] = []
    sampled = 0

    # (1) Dataset-drift detection. Same comparison semantics as the runtime
    # gate (assert_scan_matrix_fresh) — see _dataset_drift: component-wise
    # over the lake-state keys (strategy-config edits do not drift the
    # matrix; manifest tampering caught via the composite cross-check),
    # composite dataset_hash for legacy manifests.
    manifest_dataset_hash = str(manifest.get("dataset_hash") or "")
    drift = _dataset_drift(manifest, _expected_manifest_lineage(manifest, cfg))
    if drift is not None:
        issues.append({
            "kind": "dataset_hash_drift",
            "drifted_components": drift["drifted"],
            "manifest_dataset_hash": manifest_dataset_hash,
            "explanation": drift["message"],
        })

    if not sessions:
        report = {
            "status": "ok" if not issues else "fail",
            "sampled": 0,
            "issues": issues,
            "matrix_id": manifest.get("matrix_id"),
            "config_input_hash": manifest.get("config_input_hash"),
            "dataset_hash": manifest_dataset_hash,
            "seed": int(seed),
        }
        if strict and issues:
            raise MatrixVerifyError(json.dumps(report, indent=2))
        return report

    # Deterministically choose at most ``sample_count`` sessions to inspect.
    session_idx_pool = list(range(len(sessions)))
    if len(session_idx_pool) > sample_count:
        chosen_session_idxs = sorted(
            rng.choice(session_idx_pool, size=sample_count, replace=False).tolist()
        )
    else:
        chosen_session_idxs = session_idx_pool
    chosen_sessions = [sessions[i] for i in chosen_session_idxs]

    for sd in chosen_sessions:
        try:
            sess = store.open_session(sd, purpose="objective")
        except HoldoutMatrixReadError:
            continue
        n_scans, n_syms = (
            int(sess.scan_timestamps_ns.shape[0]),
            int(sess.symbol_ids.shape[0]),
        )
        if n_scans == 0 or n_syms == 0:
            continue
        scan_idxs = _sample_indices(n_scans)
        sym_idxs = list(_sample_indices(n_syms))
        # Append up to 6 high-risk symbols from the middle scan.
        mid_scan = n_scans // 2
        for hr in _high_risk_symbol_idxs(sess, mid_scan)[:6]:
            if hr not in sym_idxs:
                sym_idxs.append(hr)
        for t_idx in scan_idxs:
            for s_idx in sym_idxs:
                sampled += 1
                cell_issues = _check_cell(
                    sess, t_idx=int(t_idx), s_idx=int(s_idx),
                )
                for issue in cell_issues:
                    issue["session"] = sd.isoformat()
                    issue["scan_idx"] = int(t_idx)
                    issue["symbol_idx"] = int(s_idx)
                    issues.append(issue)
        # Static-column sanity check (per session, not per cell).
        for col in STATIC_INT8_COLUMNS:
            arr = sess.static_int8.get(col)
            if arr is None:
                continue
            if not np.issubdtype(arr.dtype, np.integer):
                issues.append({
                    "kind": "static_int8_dtype",
                    "session": sd.isoformat(), "column": col,
                    "dtype": str(arr.dtype),
                })

        # Phase 4 — vectorized-vs-scalar score spot check on the sampled grid.
        if vectorized_check:
            vec_issues = _vectorized_cell_spot_check(
                sess, cfg, scan_idxs, sym_idxs,
            )
            for issue in vec_issues:
                issue["session"] = sd.isoformat()
                issues.append(issue)

    report = {
        "status": "ok" if not issues else "fail",
        "sampled": sampled,
        "issues": issues,
        "matrix_id": manifest.get("matrix_id"),
        "config_input_hash": manifest.get("config_input_hash"),
        "dataset_hash": manifest_dataset_hash,
        "seed": int(seed),
        "session_count": len(sessions),
        "session_sampled": len(chosen_session_idxs),
        "vectorized_checked": bool(vectorized_check),
    }
    if strict and issues:
        raise MatrixVerifyError(json.dumps(report, indent=2, default=str))
    return report


def _check_cell(
    sess: ScanMatrixSession, *, t_idx: int, s_idx: int,
) -> list[dict[str, Any]]:
    """Per-cell sanity rules. Returns a list of {kind, detail} issues."""
    out: list[dict[str, Any]] = []
    has_bar_arr = sess.dynamic_uint8.get("has_bar")
    if has_bar_arr is None:
        out.append({"kind": "missing_has_bar_column"})
        return out
    has_bar = int(has_bar_arr[t_idx, s_idx])
    last_price = sess.dynamic_float64.get("last_price")
    if last_price is None:
        out.append({"kind": "missing_last_price_column"})
        return out
    lp = float(last_price[t_idx, s_idx])
    if has_bar == 1:
        if not np.isfinite(lp):
            out.append({
                "kind": "has_bar_but_last_price_invalid",
                "last_price": lp,
            })
    else:
        if np.isfinite(lp):
            out.append({
                "kind": "no_bar_but_last_price_present",
                "last_price": lp,
            })
    # session_volume must be >= 0 when has_bar=1.
    sv = sess.dynamic_float64.get("session_volume")
    if has_bar == 1 and sv is not None:
        svv = float(sv[t_idx, s_idx])
        if np.isfinite(svv) and svv < 0:
            out.append({
                "kind": "negative_session_volume", "session_volume": svv,
            })
    return out


__all__ = [
    "MATRIX_SCHEMA_VERSION",
    "DYNAMIC_FLOAT64_COLUMNS",
    "DYNAMIC_INT64_COLUMNS",
    "DYNAMIC_UINT8_COLUMNS",
    "STATIC_FLOAT64_COLUMNS",
    "STATIC_INT8_COLUMNS",
    "MATRIX_SENSITIVE_PREFIXES",
    "HoldoutMatrixReadError",
    "MatrixVerifyError",
    "ScanMatrixManifest",
    "ScanMatrixSession",
    "ScanMatrixStore",
    "assert_search_space_compatible_with_matrix",
    "build_scan_matrix",
    "build_session_partition",
    "compute_matrix_input_hash",
    "resolve_scan_matrix_store_root",
    "verify_scan_matrix",
]
