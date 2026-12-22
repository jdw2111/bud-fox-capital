"""Unit tests for Regime-Conditioned Meta-Weighter (Self-Improvement Engine v2)."""

from __future__ import annotations

from bfc.ops.meta_weighter import (
    BEAR_CRITIC_FLOOR,
    classify_macro_regime,
    compute_desk_correlation_penalties,
    compute_hierarchical_weight,
    extract_model_provider,
    map_sector_group,
)


def test_classify_macro_regime_all_four_buckets() -> None:
    assert classify_macro_regime(spread_phase="calm", hy_oas_pct=3.1, hy_oas_chg_60d=-0.1, capitulation_index=5.0) == "expansion_calm"
    assert classify_macro_regime(spread_phase="grinding_wider", hy_oas_pct=3.91, hy_oas_chg_60d=1.18, capitulation_index=13.7) == "late_cycle_widening"
    assert classify_macro_regime(spread_phase="widening_shock", hy_oas_pct=4.5, hy_oas_chg_60d=1.4, capitulation_index=45.0) == "stress_capitulation"
    assert classify_macro_regime(spread_phase="calm", hy_oas_pct=5.4, hy_oas_chg_60d=0.2, capitulation_index=75.0) == "stress_capitulation"
    assert classify_macro_regime(spread_phase="post_peak_healing", hy_oas_pct=4.1, hy_oas_chg_60d=-0.8, capitulation_index=10.0) == "early_recovery"


def test_hierarchical_weight_shrinkage_and_guardrails() -> None:
    # No live draws -> stays cleanly at bootstrap_weight (or human_prior)
    assert compute_hierarchical_weight(desk_code="technicals", human_prior=1.0, bootstrap_weight=1.18) == 1.18
    assert compute_hierarchical_weight(desk_code="earnings_guidance", human_prior=1.15) == 1.15

    # Strong positive live regime skill shifts weight upward smoothly
    w_up = compute_hierarchical_weight(
        desk_code="fundamentals",
        human_prior=1.0,
        bootstrap_weight=1.05,
        global_stats={"n": 60, "hit_rate": 0.62, "ic": 0.14, "brier": 0.21},
        regime_stats={"n": 40, "hit_rate": 0.68, "ic": 0.20, "brier": 0.19},
    )
    assert w_up > 1.25

    # Bear critic NEVER drops below 1.00 even after a bad streak in a melt-up!
    w_bear = compute_hierarchical_weight(
        desk_code="bear_critic",
        human_prior=1.50,
        global_stats={"n": 100, "hit_rate": 0.30, "ic": -0.25, "brier": 0.35},
    )
    assert w_bear >= BEAR_CRITIC_FLOOR

    # Weekly step cap prevents > +/- 0.15 single-week jump
    w_capped = compute_hierarchical_weight(
        desk_code="technicals",
        human_prior=1.0,
        global_stats={"n": 200, "hit_rate": 0.72, "ic": 0.30, "brier": 0.18},
        prev_weight=1.00,
    )
    assert w_capped == 1.15


def test_desk_correlation_penalties_discounts_lower_ic_echo() -> None:
    # Construct two nearly identical desks across 20 (company, week) draws
    keys = [(i, "2026-W50") for i in range(1, 21)]
    seq = [(-1.0 if i % 2 == 0 else 1.0) * (0.5 + (i % 5) * 0.1) for i in range(20)]
    stances = {
        "technicals": dict(zip(keys, seq)),
        "sentiment_news": dict(zip(keys, [x * 0.98 for x in seq])),  # ~1.0 correlated echo
        "fundamentals": dict(zip(keys, [((-1) ** (i // 3)) * 0.7 for i in range(20)])),  # orthogonal
    }
    ics = {"technicals": 0.15, "sentiment_news": 0.04, "fundamentals": 0.12}
    pen = compute_desk_correlation_penalties(stances, ics)

    # Higher-IC desk (`technicals`) keeps 1.0 discount; lower-IC echo (`sentiment_news`) gets penalized!
    assert pen["technicals"]["corr_discount"] == 1.0
    assert pen["sentiment_news"]["max_corr_peer"] == "technicals"
    assert pen["sentiment_news"]["corr_discount"] < 0.75
    assert pen["fundamentals"]["corr_discount"] == 1.0


def test_sector_and_model_provider_normalizers() -> None:
    assert map_sector_group("Healthcare") == "Healthcare/Biotech"
    assert map_sector_group("Technology") == "Technology"
    assert map_sector_group("Crypto") == "Crypto"
    assert extract_model_provider("openrouter:google/gemini-4-carbon") == "google"
    assert extract_model_provider("openrouter:deepseek/deepseek-v4-pro-0813") == "deepseek"
    assert extract_model_provider("openrouter:qwen/qwen4-35b-a3b") == "qwen"
    assert extract_model_provider("openrouter:anthropic/claude-opus-5.5") == "anthropic"
    assert extract_model_provider("openrouter:openai/gpt-5.4-mini") == "openai"


def test_symmetric_critic_brake_and_long_short_side_cap() -> None:
    from bfc.ops.model_portfolios import (
        apply_symmetric_critic_brake,
        check_long_short_side_cap,
        stance_to_intensity,
    )

    # 1. Exact symmetry on stance intensity
    assert stance_to_intensity(1) == 0.78
    assert stance_to_intensity(-1) == -0.78
    assert stance_to_intensity(2) == 1.00
    assert stance_to_intensity(-2) == -1.00

    # 2. Critic brake is 100% symmetric for longs vs shorts, and NEVER accelerates when agreeing
    bull_damped = apply_symmetric_critic_brake(0.78, critic_stance=-1, critic_conf=0.55, critic_weight=1.50)
    bear_damped = apply_symmetric_critic_brake(-0.78, critic_stance=1, critic_conf=0.55, critic_weight=1.50)
    assert bull_damped == -bear_damped
    assert bull_damped > 0.65  # Unanimous +1 bull cleanly clears 0.45 and 0.62!

    # Agreeing critic NEVER accelerates weak bear (-0.35 stays -0.35)
    assert apply_symmetric_critic_brake(-0.35, critic_stance=-1, critic_conf=0.90, critic_weight=1.50) == -0.35
    assert apply_symmetric_critic_brake(0.35, critic_stance=1, critic_conf=0.90, critic_weight=1.50) == 0.35

    # High-conviction Opus red-flag (-2 @ 0.90) blocks marginal +0.50 trap below 0.45
    assert apply_symmetric_critic_brake(0.50, critic_stance=-2, critic_conf=0.90, critic_weight=1.50) < 0.45
    assert apply_symmetric_critic_brake(-0.50, critic_stance=2, critic_conf=0.90, critic_weight=1.50) > -0.45

    # 3. 60% per-side slot cap on 15-slot long_short book -> max 9 shorts, max 9 longs
    nine_shorts = [{"direction": "bearish"} for _ in range(9)]
    ok_short, reason = check_long_short_side_cap(
        direction_mode="long_short",
        candidate_direction="bearish",
        open_positions=nine_shorts,
        max_positions=15,
    )
    assert ok_short is False and reason is not None
    ok_long, _ = check_long_short_side_cap(
        direction_mode="long_short",
        candidate_direction="bullish",
        open_positions=nine_shorts,
        max_positions=15,
    )
    assert ok_long is True

    # long_only portfolios are never capped by long_short_side_cap
    ten_longs = [{"direction": "bullish"} for _ in range(10)]
    ok_lo, _ = check_long_short_side_cap(
        direction_mode="long_only",
        candidate_direction="bullish",
        open_positions=ten_longs,
        max_positions=15,
    )
    assert ok_lo is True
