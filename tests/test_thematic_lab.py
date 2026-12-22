"""Unit tests for Goldman-Style Thematic Basket & Autonomous Desk-Weight Strategy Lab."""

from datetime import date, timedelta

from bfc.ops.thematic_lab import (
    STRATEGY_COMBINATIONS,
    THEMATIC_BASKETS,
    compute_curve_metrics,
    simulate_strategy_on_basket,
)


def test_baskets_and_strategies_definitions():
    assert len(THEMATIC_BASKETS) == 8
    assert len(STRATEGY_COMBINATIONS) == 6
    codes = {b["code"] for b in THEMATIC_BASKETS}
    assert "ai_infra" in codes and "biotech_glp1" in codes and "crypto_digital" in codes


def test_compute_curve_metrics_cagr_sharpe_and_drawdown():
    # Steady +2% monthly for 12 months vs +1% SPY
    rets = [0.02] * 12
    spy = [0.01] * 12
    m = compute_curve_metrics(rets, spy)
    assert m["months"] == 12
    assert m["total_return_pct"] > 26.0
    assert m["win_month_pct"] == 100.0
    assert m["max_drawdown_pct"] == 0.0
    assert m["alpha_vs_spy_pct"] > 10.0

    # Verify drawdown detection
    rets_dd = [0.10, -0.20, 0.05]
    m2 = compute_curve_metrics(rets_dd)
    assert m2["max_drawdown_pct"] == -20.0


def test_simulate_strategy_on_basket_selects_higher_momentum_winner():
    # Build 14 months of daily synthetic data for WINNER (+3%/mo) vs LOSER (-2%/mo)
    start = date(2024, 1, 1)
    days = [start + timedelta(days=i) for i in range(420)]
    winner_c = [100.0 * (1.0012 ** i) for i in range(len(days))]
    loser_c = [100.0 * (0.9992 ** i) for i in range(len(days))]
    spy_c = [100.0 * (1.0003 ** i) for i in range(len(days))]

    reb_dates = [start + timedelta(days=30 * k) for k in range(7, 14)]
    price_maps = {"WIN": (days, winner_c), "LOSE": (days, loser_c)}
    qual_maps = {"WIN": [(start, 0.35)], "LOSE": [(start, -0.10)]}

    strat_eq = STRATEGY_COMBINATIONS[0]
    strat_mom = STRATEGY_COMBINATIONS[2]  # momentum_tech_only (trend-gated)
    res_eq = simulate_strategy_on_basket(strat_eq, reb_dates, price_maps, qual_maps, [], {}, (days, spy_c))
    res_mom = simulate_strategy_on_basket(strat_mom, reb_dates, price_maps, qual_maps, [], {}, (days, spy_c))

    assert res_mom["metrics"]["total_return_pct"] > res_eq["metrics"]["total_return_pct"]
