"""Unit tests for Trade Lab payoff math, Strategy Backtester, and Ask Bud Copilot ticker extraction."""

from __future__ import annotations

from bfc.ops.backtest import simulate_signal_replay
from bfc.ops.copilot import extract_mentioned_tickers
from bfc.ops.tradelab import compute_custom_strategy_payoff


def test_tradelab_vertical_spread_and_iron_condor() -> None:
    # 1. Bear Put Spread: BUY $120P @ $8.00, SELL $110P @ $4.40 -> debit $3.60, max gain $6.40, BE $116.40
    res = compute_custom_strategy_payoff(
        120.0,
        [
            {"side": "BUY", "right": "P", "strike": 120, "expiry": "2027-01-22", "mid": 8.0},
            {"side": "SELL", "right": "P", "strike": 110, "expiry": "2027-01-22", "mid": 4.4},
        ],
        account_nav_usd=100000.0,
        risk_pct=2.0,
    )
    assert res["is_credit"] is False
    assert res["net_debit_or_credit"] == 3.6
    assert res["max_risk_per_share"] == 3.6
    assert res["max_reward_per_share"] == 6.4
    assert res["breakevens"] == [116.4]
    assert res["recommended_contracts"] == 5  # $2000 / $360 = 5 contracts

    # 2. 4-Leg Iron Condor: credit spread with 2 breakevens
    ic = compute_custom_strategy_payoff(
        100.0,
        [
            {"side": "BUY", "right": "P", "strike": 85, "expiry": "2027-01-22", "mid": 1.0},
            {"side": "SELL", "right": "P", "strike": 90, "expiry": "2027-01-22", "mid": 2.5},
            {"side": "SELL", "right": "C", "strike": 110, "expiry": "2027-01-22", "mid": 2.5},
            {"side": "BUY", "right": "C", "strike": 115, "expiry": "2027-01-22", "mid": 1.0},
        ],
    )
    assert ic["is_credit"] is True
    assert ic["net_debit_or_credit"] == -3.0
    assert ic["max_reward_per_share"] == 3.0
    assert ic["max_risk_per_share"] == 2.0
    assert len(ic["breakevens"]) == 2
    assert ic["breakevens"][0] == 87.0 and ic["breakevens"][1] == 113.0

    # 3. Single Long Call: unlimited profit, bounded max loss
    lc = compute_custom_strategy_payoff(
        100.0,
        [{"side": "BUY", "right": "C", "strike": 100, "expiry": "2027-01-22", "mid": 5.0}],
    )
    assert lc["unlimited_profit"] is True
    assert lc["max_risk_per_share"] == 5.0


def test_signal_replay_backtester_tp_and_sl() -> None:
    dates = [f"2026-01-{i:02d}" for i in range(1, 21)]
    # Asset 1 rallies +25% (triggers +20% TP), Asset 2 drops -12% (triggers -8% SL)
    closes = {}
    spy = {}
    for idx, d in enumerate(dates):
        closes[d] = {
            1: 100.0 * (1.0 + 0.02 * idx),
            2: 100.0 * (1.0 - 0.015 * idx),
        }
        spy[d] = 500.0 * (1.0 + 0.002 * idx)

    signals = {
        dates[0]: [
            {"company_id": 1, "score": 0.70},
            {"company_id": 2, "score": 0.65},
        ]
    }
    out = simulate_signal_replay(
        dates=dates,
        closes_by_date=closes,
        signals_by_date=signals,
        spy_by_date=spy,
        ticker_by_cid={1: "WINNER", 2: "LOSER"},
        min_abs_score=0.50,
        stop_loss_pct=8.0,
        take_profit_pct=20.0,
        max_hold_days=30,
        position_size_pct=10.0,
    )
    reasons = {t["ticker"]: t["exit_reason"] for t in out["sample_trades"]}
    assert reasons["WINNER"] == "take_profit"
    assert reasons["LOSER"] == "stop_loss"
    assert out["stats"]["total_return_pct"] > 0
    assert out["stats"]["win_rate_pct"] == 50.0


def test_copilot_extract_mentioned_tickers() -> None:
    universe = {"NVDA", "TSM", "BTC", "ETH", "SOL", "ALL", "NOW", "LOW", "VRT"}
    q = "Compare our Bear Critic views on $NVDA vs TSM and check how BTC and VRT look right now."
    found = extract_mentioned_tickers(q, universe)
    assert found == ["NVDA", "TSM", "BTC", "VRT"]
