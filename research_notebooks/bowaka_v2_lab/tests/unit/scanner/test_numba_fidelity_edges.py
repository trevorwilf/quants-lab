"""The release gate requires real compilation and guards nonfinite inputs."""
import os

import numpy as np
import pandas as pd
import pytest

from bowaka_v2_lab.features import _numba_scan_features as kernels
from bowaka_v2_lab.features.forming_bar import compute_prior_daily_baselines
from tests.unit.scanner.test_numba_scan_feature_parity import (
    test_baselines_kernel_matches_pure_python as _check_baselines,
    test_build_columns_kernel_matches_pure_python as _check_columns,
)


def test_compiled_nopython_path_really_executes():
    if not kernels._NUMBA_AVAILABLE and not os.environ.get("BOWAKA_REQUIRE_NUMBA"):
        pytest.skip("optional Numba unavailable; release target requires it")
    assert kernels._NUMBA_AVAILABLE, "Numba release gate cannot pass using the Python fallback"
    import numba
    assert not numba.config.DISABLE_JIT, "NUMBA_DISABLE_JIT disables the implementation being tested"
    _check_baselines("small")
    _check_columns("small")
    assert kernels.compute_baselines_nb.nopython_signatures
    assert kernels.build_session_columns_nb.nopython_signatures


@pytest.mark.parametrize("column", ["open", "high", "low", "close", "volume"])
@pytest.mark.parametrize("value", [np.nan, np.inf, -np.inf])
def test_nonfinite_daily_inputs_preserve_reference_semantics(column, value, monkeypatch):
    prices = np.arange(30, dtype=float) + 10
    frame = pd.DataFrame({"open": prices, "close": prices, "high": prices + 1,
                          "low": prices - 1, "volume": np.ones(30) * 100_000})
    frame.loc[10, column] = value
    expected = compute_prior_daily_baselines(frame, use_numba=False)
    def forbidden(*args, **kwargs):
        raise AssertionError("nonfinite inputs must use the canonical pandas implementation")
    monkeypatch.setattr(kernels, "compute_baselines_nb", forbidden)
    actual = compute_prior_daily_baselines(frame, use_numba=True)
    for key, value in expected.items():
        if value is None:
            assert actual[key] is None
        elif np.isnan(value):
            assert np.isnan(actual[key])
        else:
            assert actual[key] == value


@pytest.mark.parametrize("size", [0, 1, 13, 14, 15, 19, 20, 21, 200])
def test_daily_warmup_and_zero_values(size):
    rng = np.random.default_rng(145)
    prices = rng.uniform(0, 20, size)
    frame = pd.DataFrame({"open": prices, "close": prices, "high": prices + 1,
                          "low": np.maximum(0, prices - 1), "volume": rng.integers(0, 10**8, size)})
    if size:
        frame.loc[size - 1, ["open", "close", "volume"]] = 0
    a = compute_prior_daily_baselines(frame, use_numba=False)
    b = compute_prior_daily_baselines(frame, use_numba=True)
    for key in a:
        if a[key] is None:
            assert b[key] is None
        else:
            np.testing.assert_allclose(b[key], a[key], atol=1e-10, rtol=1e-9, equal_nan=True)
