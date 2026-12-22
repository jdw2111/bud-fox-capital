"""Unit tests for the resumable full-universe multi-desk sweeper."""

from bfc.ops.sweeper import SweepTarget, interleave_sweep_targets, order_desk_queue_lpt


def _t(cid: int, ticker: str, bucket: str) -> SweepTarget:
    return SweepTarget(
        company_id=cid,
        ticker=ticker,
        sector="Biotechnology" if bucket == "biotech" else "Technology",
        bucket=bucket,
        adv_usd_20d=100_000_000,
        fresh_desks=0,
    )


def test_interleave_sweep_targets_preserves_ratio_and_tails() -> None:
    core = [_t(1, "AAPL", "core"), _t(2, "MSFT", "core"), _t(3, "NVDA", "core"), _t(4, "AMZN", "core"), _t(5, "META", "core")]
    bio = [_t(10, "LLY", "biotech"), _t(11, "VRTX", "biotech")]

    ordered = interleave_sweep_targets(core, bio, core_per_biotech=2)
    assert [t.ticker for t in ordered] == ["AAPL", "MSFT", "LLY", "NVDA", "AMZN", "VRTX", "META"]


def test_order_desk_queue_lpt_schedules_reasoning_first_interleaved() -> None:
    counts = {
        "technicals": 2,
        "momentum": 1,
        "fundamentals": 2,
        "options_vol": 2,
    }
    reasoning = {"fundamentals", "options_vol", "bear_critic"}
    q = order_desk_queue_lpt(counts, reasoning)

    # First 4 items must all be reasoning desks, interleaved across desks
    assert q[:4] == ["fundamentals", "options_vol", "fundamentals", "options_vol"]
    # Remaining 3 items must be fast desks
    assert sorted(q[4:]) == ["momentum", "technicals", "technicals"]
