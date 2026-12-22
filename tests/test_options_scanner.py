"""Unit tests for the Options Strategy Opportunity Finder & R:R Edge Scorer."""

from bfc.ops.options_scanner import VALID_STRATEGIES, score_vertical_spread_candidate


def test_vertical_spread_scorer_rewards_tight_be_cheap_vol_and_consensus():
    hi_score, hi_reasons = score_vertical_spread_candidate(
        rr=2.6,
        be_move_pct=3.5,
        implied_move_pct=9.5,  # 0.37x implied move -> very reachable
        vrp_pts=-6.0,          # cheap vol
        iv_rank=18.0,
        consensus_score=0.68,
        is_bullish=True,
        min_oi=1200,
        max_spread_pct=4.5,
        catalyst_before_exp=False,
    )
    lo_score, _ = score_vertical_spread_candidate(
        rr=1.1,
        be_move_pct=14.0,
        implied_move_pct=8.0,  # 1.75x implied move -> lottery ticket
        vrp_pts=15.0,          # rich vol
        iv_rank=85.0,
        consensus_score=-0.45, # fighting desks
        is_bullish=True,
        min_oi=5,
        max_spread_pct=28.0,
        catalyst_before_exp=True,
    )
    assert hi_score >= 85.0
    assert lo_score <= 35.0
    assert hi_score > lo_score + 45.0
    assert any("R:R" in r for r in hi_reasons)
    assert any("implied move" in r for r in hi_reasons)


def test_valid_strategies_contains_all_eight_playbooks():
    assert set(VALID_STRATEGIES) == {
        "call_spread",
        "put_spread",
        "iron_condor",
        "cheap_convexity",
        "leaps_call",
        "pmcc_diagonal",
        "gamma_flow",
        "calendar_spread",
    }
