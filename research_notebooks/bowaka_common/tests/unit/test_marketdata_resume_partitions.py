"""Resume reads only requested symbol-months, without mistaking a file for coverage."""
from __future__ import annotations

import logging
from datetime import date

import pandas as pd
import pytest

from bowaka_common.marketdata import backfill as bf, layout


@pytest.mark.parametrize("stage", ["quotes", "quotes_fine", "trades", "minute", "shared"])
@pytest.mark.parametrize("resume", [True, False])
def test_resume_reads_only_target_partitions_and_still_fetches_holes(tmp_path, monkeypatch, stage, resume):
    cfg = bf.BackfillConfig(
        api_key="x", api_secret="x", paper=True, feed="sip", lake_root=tmp_path,
        start_date=date(2025, 1, 1), end_date=date(2025, 1, 31), resume=resume,
    )
    # Use actual targets, not the cfg range: also exercises year/month boundaries.
    targets = pd.DataFrame([
        {"symbol": "AAA", "session_date": "2025-01-02"},
        {"symbol": "AAA", "session_date": "2025-01-03"},  # hole in present month
        {"symbol": "BBB", "session_date": "2025-02-03"},
        {"symbol": "BBB", "session_date": "2025-03-03"},  # absent month
        {"symbol": "CCC", "session_date": "2024-12-31"},  # unreadable month
    ])
    path_functions = {
        "quotes": lambda s, y, m: layout.quotes_path(tmp_path, s, y, m, feed="sip"),
        "quotes_fine": lambda s, y, m: layout.quotes_fine_path(tmp_path, s, y, m, feed="sip"),
        "trades": lambda s, y, m: layout.trades_path(tmp_path, s, y, m, feed="sip"),
        "minute": lambda s, y, m: bf.minute_file(cfg, s, y, m),
    }
    paths = [path_functions[s] for s in (["quotes", "quotes_fine"] if stage == "shared" else [stage])]
    expected_reads = set()
    for path_for in paths:
        for sym in ("AAA", "BBB"):
            for year, month, day in ((2024, 12, 31), (2025, 1, 2), (2025, 2, 3)):
                path = path_for(sym, year, month)
                path.parent.mkdir(parents=True, exist_ok=True)
                pd.DataFrame({"timestamp": [pd.Timestamp(date(year, month, day), tz="UTC")]}).to_parquet(path)
        corrupt = path_for("CCC", 2024, 12)
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_bytes(b"injected invalid parquet")
        expected_reads.update([path_for("AAA", 2025, 1), path_for("BBB", 2025, 2), corrupt])

    reads = []
    real_read = pd.read_parquet

    def read_spy(path, *args, **kwargs):
        assert kwargs.get("columns") == ["timestamp"]
        reads.append(path)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(pd, "read_parquet", read_spy)
    fetched = []

    def empty_fetcher(batch, *args):
        start = args[-2]  # minute bars also supply timeframe first
        fetched.extend((sym, start.date()) for sym in batch)
        return {}  # avoid writes: test resume selection only

    funcs = {
        "quotes": (bf.fetch_quotes, "quotes_fetcher"),
        "quotes_fine": (bf.fetch_quotes_fine, "quotes_fetcher"),
        "trades": (bf.fetch_trades, "trades_fetcher"),
        "minute": (bf.fetch_minute_bars, "bars_fetcher"),
        "shared": (bf.fetch_quotes_and_fine, "quotes_fetcher"),
    }
    func, keyword = funcs[stage]
    result = func(cfg, targets, logging.getLogger(__name__), bf.RateLimiter(100000),
                  **{keyword: empty_fetcher})
    if resume:
        assert set(reads) == expected_reads and len(reads) == len(expected_reads)
        assert sorted(fetched) == [("AAA", date(2025, 1, 3)), ("BBB", date(2025, 3, 3)),
                                   ("CCC", date(2024, 12, 31))]
    else:
        assert reads == [] and len(fetched) == 5
    for stats in (result if stage == "shared" else [result]):
        assert stats["pairs_skipped_resume"] == (2 if resume else 0)
        assert stats["pairs_empty"] == (3 if resume else 5)
        assert stats["pairs_requested"] == 5
