"""Unit tests for Regime-Conditioned Pattern Analog Matcher & Cross-Regime Backtester."""

from bfc.ops.regime_analogs import (
    classify_spy_stretch_band,
    decluster_candidates,
    macro_context_similarity,
    normalize_price_window,
    summarize_forward_outcomes,
    trajectory_similarity,
)


def test_trajectory_similarity_distinguishes_identical_vs_inverted():
    up = normalize_price_window([100, 102, 105, 104, 108, 112, 115, 120])
    up_scaled = normalize_price_window([50, 51, 52.5, 52, 54, 56, 57.5, 60])
    down = normalize_price_window([100, 98, 95, 96, 92, 88, 85, 80])
    assert trajectory_similarity(up, up_scaled) > 0.99
    assert trajectory_similarity(up, down) < 0.25


def test_macro_context_similarity_rewards_matching_credit_and_vol():
    easy_now = {"hy_oas_pct": 3.1, "yield_curve_10y2y": 0.45, "vix": 15.0, "fed_funds": 3.5, "spy_vs_200d_pct": 6.0}
    easy_past = {"hy_oas_pct": 3.3, "yield_curve_10y2y": 0.50, "vix": 16.0, "fed_funds": 3.25, "spy_vs_200d_pct": 5.0}
    stress_past = {"hy_oas_pct": 8.5, "yield_curve_10y2y": -0.80, "vix": 42.0, "fed_funds": 0.25, "spy_vs_200d_pct": -18.0}
    sim_easy = macro_context_similarity(easy_now, easy_past)
    sim_stress = macro_context_similarity(easy_now, stress_past)
    assert sim_easy > 0.95
    assert sim_stress < 0.10


def test_spy_stretch_band_and_declustering():
    assert classify_spy_stretch_band(-8.5) == "cheap_pullback"
    assert classify_spy_stretch_band(2.0) == "fair_midcycle"
    assert classify_spy_stretch_band(12.5) == "expensive_stretched"

    cands = [
        {"_idx": 100, "joint_score": 0.92},
        {"_idx": 105, "joint_score": 0.91},  # within gap -> suppressed
        {"_idx": 140, "joint_score": 0.85},  # distinct episode -> kept
    ]
    picked = decluster_candidates(cands, score_key="joint_score", min_gap_indices=20, top_k=5)
    assert [p["_idx"] for p in picked] == [100, 140]


def test_summarize_forward_outcomes():
    eps = [
        {"fwd_20d_pct": 5.0, "fwd_60d_pct": 12.0, "fwd_120d_pct": 20.0, "max_dd_60d_pct": -3.0},
        {"fwd_20d_pct": -2.0, "fwd_60d_pct": 6.0, "fwd_120d_pct": 10.0, "max_dd_60d_pct": -7.0},
        {"fwd_20d_pct": 3.0, "fwd_60d_pct": -4.0, "fwd_120d_pct": -1.0, "max_dd_60d_pct": -9.0},
    ]
    s = summarize_forward_outcomes(eps)
    assert s["count"] == 3
    assert s["fwd_60d"]["win_rate_pct"] == 66.7
    assert s["fwd_60d"]["median_pct"] == 6.0
    assert s["median_max_dd_60d_pct"] == -7.0
