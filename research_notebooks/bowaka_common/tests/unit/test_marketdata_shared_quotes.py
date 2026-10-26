"""One raw quote download, unchanged products and independent resume state."""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date

import pandas as pd
import pytest

from bowaka_common.marketdata import backfill as bf, layout


LOG = logging.getLogger(__name__)


def _cfg(root):
    return bf.BackfillConfig(
        api_key="x", api_secret="x", paper=True, feed="sip", lake_root=root,
        start_date=date(2024, 12, 31), end_date=date(2025, 3, 10), resume=True,
    )


def _targets(sessions, symbols=("AAA", "BBB")):
    return pd.DataFrame([{"session_date": s, "symbol": sym} for s in sessions for sym in symbols])


def _ticks(batch, start, end):
    # Unsorted timestamps, distinct NBBO at the SAME timestamp, an exact
    # duplicate, pre/post-market quotes, and genuine sub-minute observations.
    opening = pd.Timestamp(f"{start.date()} 09:30", tz="America/New_York").tz_convert("UTC")
    offsets = [65, -17, 0, 0, 15, 30, 45, 45, 60, 23420]
    return {
        sym: [] if sym == "EMPTY" else [
            {"symbol": sym, "timestamp": opening + pd.Timedelta(seconds=offset),
             "bid": 10.0 + (i if i != 7 else 6) / 100,
             "ask": 10.2 + (i if i != 7 else 6) / 100,
             "bid_size": 100.0, "ask_size": 200.0, "conditions": "R",
             "bid_exchange": "V", "ask_exchange": "Q", "tape": "C"}
            for i, offset in enumerate(offsets)
        ] for sym in batch
    }


@pytest.fixture(autouse=True)
def _small_worker_pool(monkeypatch):
    monkeypatch.setenv("QUOTE_FETCH_WORKERS", "2")
    monkeypatch.setenv("QUOTE_FINE_FETCH_WORKERS", "2")


def _assert_same_lakes(left, right):
    paths = sorted(p.relative_to(left) for p in left.rglob("part.parquet"))
    assert paths == sorted(p.relative_to(right) for p in right.rglob("part.parquet"))
    assert paths
    for path in paths:
        pd.testing.assert_frame_equal(pd.read_parquet(left / path), pd.read_parquet(right / path))
        assert (left / path).read_bytes() == (right / path).read_bytes(), path


@pytest.mark.parametrize("samples", [None, 0, 4, 7])
def test_shared_outputs_byte_identical_with_half_the_fetches(tmp_path, samples):
    cfg = _cfg(tmp_path / "separate")
    targets = _targets(["2024-12-31", "2025-01-02", "2025-03-07", "2025-03-10"],
                       ("AAA", "BBB", "EMPTY"))
    limiter = bf.RateLimiter(100000)
    calls = []

    def fetcher(batch, start, end):
        calls.append((tuple(batch), start))
        return _ticks(batch, start, end)

    quote_stats = bf.fetch_quotes(cfg, targets, LOG, limiter, quotes_fetcher=fetcher, batch_size=2)
    fine_stats = bf.fetch_quotes_fine(cfg, targets, LOG, limiter, quotes_fetcher=fetcher,
                                    batch_size=2, samples_per_minute=samples)
    separate_calls = len(calls)
    calls.clear()
    shared_cfg = replace(cfg, lake_root=tmp_path / "shared")
    shared_stats = bf.fetch_quotes_and_fine(shared_cfg, targets, LOG, limiter,
                                          quotes_fetcher=fetcher, batch_size=2,
                                          samples_per_minute=samples)
    assert shared_stats == (quote_stats, fine_stats)
    assert separate_calls == 16 and len(calls) == 8
    _assert_same_lakes(cfg.lake_root, shared_cfg.lake_root)


def test_shared_resume_is_independent_and_does_not_rewrite_completed_products(tmp_path):
    cfg = _cfg(tmp_path)
    limiter = bf.RateLimiter(100000)
    targets = _targets(["2025-01-02"], ("AAA", "BBB", "CCC"))
    bf.fetch_quotes(cfg, targets.iloc[[0]], LOG, limiter, quotes_fetcher=_ticks)
    bf.fetch_quotes_fine(cfg, targets.iloc[[1]], LOG, limiter, quotes_fetcher=_ticks, samples_per_minute=4)
    completed = [layout.quotes_path(tmp_path, "AAA", 2025, 1, feed="sip"),
                 layout.quotes_fine_path(tmp_path, "BBB", 2025, 1, feed="sip")]
    snapshots = [(p.read_bytes(), p.stat().st_mtime_ns) for p in completed]
    calls = []

    def fetcher(batch, start, end):
        calls.extend(batch)
        return _ticks(batch, start, end)

    stats = bf.fetch_quotes_and_fine(cfg, targets, LOG, limiter, quotes_fetcher=fetcher,
                                     batch_size=1, samples_per_minute=4)
    assert sorted(calls) == ["AAA", "BBB", "CCC"]  # CCC is downloaded only once.
    for st in stats:
        assert st["pairs_written"] == 2 and st["pairs_skipped_resume"] == 1
    assert snapshots == [(p.read_bytes(), p.stat().st_mtime_ns) for p in completed]
    calls.clear()
    stats = bf.fetch_quotes_and_fine(cfg, targets, LOG, limiter, quotes_fetcher=fetcher)
    assert calls == []
    for st in stats:
        assert st["pairs_skipped_resume"] == 3 and st["months_written"] == 0


def test_shared_failures_only_count_for_affected_product_and_remain_retryable(tmp_path):
    cfg = _cfg(tmp_path)
    targets = _targets(["2025-01-02"], ("AAA", "BBB", "EMPTY"))
    limiter = bf.RateLimiter(100000)
    bf.fetch_quotes(cfg, targets.iloc[[0]], LOG, limiter, quotes_fetcher=_ticks)
    bf.fetch_quotes_fine(cfg, targets.iloc[[1]], LOG, limiter, quotes_fetcher=_ticks)

    def fail_aaa(batch, start, end):
        if "AAA" in batch:
            raise RuntimeError("injected download failure")
        return _ticks(batch, start, end)

    quotes, fine = bf.fetch_quotes_and_fine(cfg, targets, LOG, limiter,
                                          quotes_fetcher=fail_aaa, batch_size=1)
    assert quotes["batches_failed"] == 0 and quotes["pairs_written"] == 1
    assert fine["batches_failed"] == 1 and fine["pairs_written"] == 0
    assert quotes["pairs_empty"] == fine["pairs_empty"] == 1
    quotes, fine = bf.fetch_quotes_and_fine(cfg, targets.iloc[:2], LOG, limiter, quotes_fetcher=_ticks)
    assert quotes["pairs_written"] == 0 and quotes["pairs_skipped_resume"] == 2
    assert fine["pairs_written"] == 1 and fine["pairs_skipped_resume"] == 1
    assert fine["batches_failed"] == 0


def test_shared_partial_month_merge_matches_separate_stages(tmp_path):
    cfg = _cfg(tmp_path / "separate")
    shared_cfg = replace(cfg, lake_root=tmp_path / "shared")
    limiter = bf.RateLimiter(100000)
    targets = _targets(["2025-01-02", "2025-01-03"], ("AAA",))
    for seed_cfg in (cfg, shared_cfg):
        bf.fetch_quotes(seed_cfg, targets.iloc[[0]], LOG, limiter, quotes_fetcher=_ticks)
        bf.fetch_quotes_fine(seed_cfg, targets.iloc[[1]], LOG, limiter,
                             quotes_fetcher=_ticks, samples_per_minute=4)
    separate = (
        bf.fetch_quotes(cfg, targets, LOG, limiter, quotes_fetcher=_ticks),
        bf.fetch_quotes_fine(cfg, targets, LOG, limiter, quotes_fetcher=_ticks, samples_per_minute=4),
    )
    shared = bf.fetch_quotes_and_fine(shared_cfg, targets, LOG, limiter,
                                     quotes_fetcher=_ticks, samples_per_minute=4)
    assert shared == separate
    assert all(st["pairs_written"] == st["pairs_skipped_resume"] == 1 for st in shared)
    _assert_same_lakes(cfg.lake_root, shared_cfg.lake_root)


@pytest.mark.parametrize("interrupt_between_products", [False, True])
def test_shared_resume_after_interruption_matches_uninterrupted_output(tmp_path, monkeypatch,
                                                                     interrupt_between_products):
    targets = _targets(["2025-01-31", "2025-02-03", "2025-03-03"])
    cfg = _cfg(tmp_path / "interrupted")
    limiter = bf.RateLimiter(100000)
    clean_cfg = replace(cfg, lake_root=tmp_path / "clean")
    bf.fetch_quotes_and_fine(clean_cfg, targets, LOG, limiter, quotes_fetcher=_ticks, samples_per_minute=4)

    def interrupted_fetch(batch, start, end):
        if start.month == 2:
            raise KeyboardInterrupt("injected session interruption")
        return _ticks(batch, start, end)

    def interrupted_flush(*args):
        raise KeyboardInterrupt("injected interruption between product writes")

    with monkeypatch.context() as patch:
        if interrupt_between_products:
            patch.setattr(bf, "_flush_accumulated_trade_months", interrupted_flush)
        with pytest.raises(KeyboardInterrupt):
            bf.fetch_quotes_and_fine(cfg, targets, LOG, limiter, quotes_fetcher=interrupted_fetch,
                                     samples_per_minute=4)
    assert layout.quotes_path(cfg.lake_root, "AAA", 2025, 1, feed="sip").exists()
    stats = bf.fetch_quotes_and_fine(cfg, targets, LOG, limiter, quotes_fetcher=_ticks, samples_per_minute=4)
    assert stats[0]["pairs_skipped_resume"] == 2
    assert stats[1]["pairs_skipped_resume"] == (0 if interrupt_between_products else 2)
    _assert_same_lakes(clean_cfg.lake_root, cfg.lake_root)


def test_shared_resume_false_refetches_both_products(tmp_path):
    cfg = replace(_cfg(tmp_path), resume=False)
    targets = _targets(["2025-01-02"])
    for _ in range(2):
        stats = bf.fetch_quotes_and_fine(cfg, targets, LOG, bf.RateLimiter(100000), quotes_fetcher=_ticks)
        assert all(st["pairs_written"] == 2 and st["pairs_skipped_resume"] == 0 for st in stats)


@pytest.mark.parametrize("targets", [None, pd.DataFrame()])
def test_shared_empty_targets_are_noop(tmp_path, targets):
    def unexpected(*args):
        pytest.fail("empty targets must not fetch")

    stats = bf.fetch_quotes_and_fine(_cfg(tmp_path), targets, LOG, bf.RateLimiter(100000),
                                    quotes_fetcher=unexpected)
    assert all(st["pairs_requested"] == st["months_written"] == 0 for st in stats)
