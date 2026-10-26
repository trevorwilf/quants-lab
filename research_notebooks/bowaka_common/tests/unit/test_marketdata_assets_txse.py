"""Exercise asset parsing through the real SDK with an injected HTTP response."""
from datetime import date
import logging
from unittest.mock import patch

import pandas as pd
import pytest
from pydantic import ValidationError

pytest.importorskip("alpaca")
from alpaca.trading.client import TradingClient

from bowaka_common.marketdata.backfill import (
    BackfillConfig,
    fetch_assets,
    make_alpaca_assets_fetcher,
)
from bowaka_common.marketdata.layout import assets_path


def _asset(symbol="AAA", exchange="NASDAQ", **changes):
    row = {
        "id": "904837e3-3b76-47ec-b432-046db621571b",
        "class": "us_equity",
        "exchange": exchange,
        "symbol": symbol,
        "name": f"{symbol} Industries",
        "status": "active",
        "tradable": True,
        "marginable": True,
        "shortable": True,
        "easy_to_borrow": True,
        "fractionable": True,
    }
    return {**row, **changes}


@pytest.fixture
def cfg(tmp_path):
    return BackfillConfig(
        api_key="test-key",
        api_secret="test-secret",
        paper=True,
        feed="sip",
        start_date=date(2026, 10, 8),
        end_date=date(2026, 10, 23),
        lake_root=tmp_path,
        resume=False,
    )


def test_asset_list_accepts_txse_without_losing_other_assets(cfg):
    payload = [_asset(), _asset("TEX", "TXSE")]
    with patch.object(TradingClient, "get", return_value=payload) as get:
        assets = list(make_alpaca_assets_fetcher(cfg)())
    assert [(a.symbol, a.exchange) for a in assets] == [
        ("AAA", "NASDAQ"), ("TEX", "TXSE")
    ]
    assert assets[0].asset_class == "us_equity"
    get.assert_called_once_with(
        "/assets", {"asset_class": "us_equity", "status": "active"}
    )


def test_txse_does_not_change_existing_universe_filters(cfg):
    payload = [
        _asset(),
        _asset("TEX", "TXSE"),
        _asset("OTCX", "OTC"),
        _asset("DEAD", tradable=False),
        _asset("ETFY", name="Example ETF Trust"),
    ]
    with patch.object(TradingClient, "get", return_value=payload):
        snapshot, frame = fetch_assets(cfg, logging.getLogger(__name__))
    assert frame["symbol"].tolist() == ["AAA"]
    pd.testing.assert_frame_equal(
        pd.read_parquet(assets_path(cfg.lake_root, snapshot)), frame
    )


@pytest.mark.parametrize("changes", [
    {"exchange": "NOT_A_REAL_EXCHANGE"},
    {"exchange": "TXSE", "tradable": "not-a-boolean"},
    {"exchange": "TXSE", "status": "invalid-status"},
    {"exchange": "TXSE", "id": "invalid-uuid"},
])
def test_asset_validation_still_rejects_invalid_fields(cfg, changes):
    with patch.object(TradingClient, "get", return_value=[_asset(**changes)]):
        with pytest.raises(ValidationError):
            make_alpaca_assets_fetcher(cfg)()


def test_asset_request_errors_still_propagate(cfg):
    with patch.object(TradingClient, "get", side_effect=RuntimeError("request failed")):
        with pytest.raises(RuntimeError, match="request failed"):
            make_alpaca_assets_fetcher(cfg)()
