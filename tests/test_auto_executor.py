from __future__ import annotations

from datetime import date

from bfc.ops.auto_executor import _check_option_legs_liquidity, _score_pending_proposal_for_mandate
from bfc.ops.portfolio_advisor import evaluate_holdings_actions, resolve_portfolio_prefs

LIQUID_CALL_LEGS = [
    {"side": "BUY", "right": "CALL", "strike": 80.0, "expiry": "2027-02-19", "bid": 4.80, "ask": 5.10, "mid": 4.95, "oi": 240},
    {"side": "SELL", "right": "CALL", "strike": 90.0, "expiry": "2027-02-19", "bid": 1.75, "ask": 1.95, "mid": 1.85, "oi": 310},
]

LIQUID_PUT_LEGS = [
    {"side": "BUY", "right": "PUT", "strike": 100.0, "expiry": "2027-02-19", "bid": 4.40, "ask": 4.70, "mid": 4.55, "oi": 420},
    {"side": "SELL", "right": "PUT", "strike": 90.0, "expiry": "2027-02-19", "bid": 1.60, "ask": 1.75, "mid": 1.675, "oi": 290},
]


def test_mandate_scorer_skips_held_overweight_and_unhedged_catalysts() -> None:
    prefs = resolve_portfolio_prefs({"preset": "capital_preservation_alpha"})
    today = date(2026, 12, 18)

    # 1. Already held -> ineligible
    ok, _sc, why = _score_pending_proposal_for_mandate(
        {"ticker": "NVDA", "sector": "Information Technology", "proposed_structure": {"structure_kind": "equity_long", "consensus_score": 0.72}},
        held_tickers={"NVDA"},
        sector_counts={"Information Technology": 2},
        total_open=10,
        prefs=prefs,
        today=today,
    )
    assert not ok
    assert "Already held" in why

    # 2. Overweight sector -> ineligible (3/11 = 27.3% > 25% cap + 2%)
    ok2, _sc2, why2 = _score_pending_proposal_for_mandate(
        {"ticker": "AMD", "sector": "Information Technology", "proposed_structure": {"structure_kind": "call_spread", "consensus_score": 0.75, "legs": LIQUID_CALL_LEGS}},
        held_tickers={"NVDA", "MU", "CRDO"},
        sector_counts={"Information Technology": 3},
        total_open=10,
        prefs=prefs,
        today=today,
    )
    assert not ok2
    assert "sector cap" in why2.lower()

    # 3. Unhedged equity with earnings in 4 days -> blocked by Catalyst Guard
    ok3, _sc3, why3 = _score_pending_proposal_for_mandate(
        {
            "ticker": "XOM",
            "sector": "Energy",
            "next_event_date": date(2026, 12, 22),
            "proposed_structure": {"structure_kind": "equity_long", "consensus_score": 0.70},
        },
        held_tickers=set(),
        sector_counts={},
        total_open=10,
        prefs=prefs,
        today=today,
    )
    assert not ok3
    assert "Catalyst Guard" in why3

    # 4. Defined-risk liquid spread in a NEW sector with strong R:R -> eligible & high score!
    ok4, sc4, why4 = _score_pending_proposal_for_mandate(
        {
            "ticker": "DINO",
            "sector": "Energy",
            "next_event_date": date(2027, 2, 18),
            "proposed_structure": {
                "structure_kind": "call_spread",
                "consensus_score": 0.74,
                "est_max_loss_usd": 1000,
                "est_max_gain_usd": 2400,
                "legs": LIQUID_CALL_LEGS,
            },
        },
        held_tickers={"NVDA"},
        sector_counts={"Information Technology": 1},
        total_open=10,
        prefs=prefs,
        today=today,
    )
    assert ok4
    assert sc4 >= 85.0
    assert "defined-risk" in why4


def test_option_liquidity_gate_blocks_wide_zero_bid_low_oi_and_legless() -> None:
    # Missing legs
    ok, why = _check_option_legs_liquidity("put_spread", [])
    assert not ok and "Missing" in why

    # Zero bid leg
    ok, why = _check_option_legs_liquidity("put_spread", [
        {"side": "BUY", "strike": 35.0, "bid": 0.0, "ask": 0.75, "oi": 100},
        {"side": "SELL", "strike": 32.5, "bid": 0.25, "ask": 0.35, "oi": 100},
    ])
    assert not ok and "Illiquid" in why

    # Wide bid-ask (>22% and >$0.15)
    ok, why = _check_option_legs_liquidity("put_spread", [
        {"side": "BUY", "strike": 62.5, "bid": 1.40, "ask": 2.40, "oi": 120},
        {"side": "SELL", "strike": 57.5, "bid": 0.40, "ask": 0.50, "oi": 120},
    ])
    assert not ok and "Wide option bid-ask" in why

    # Low OI (<25)
    ok, why = _check_option_legs_liquidity("call_spread", [
        {"side": "BUY", "strike": 100.0, "bid": 4.90, "ask": 5.10, "oi": 5},
        {"side": "SELL", "strike": 110.0, "bid": 1.90, "ask": 2.10, "oi": 150},
    ])
    assert not ok and "Low option OI" in why

    # Liquid spread passes
    ok, _ = _check_option_legs_liquidity("call_spread", LIQUID_CALL_LEGS)
    assert ok


def test_directional_balance_guard_blocks_excess_bearish_and_rewards_rebalance() -> None:
    prefs = resolve_portfolio_prefs({"preset": "capital_preservation_alpha"})  # net_min=+15%, net_max=+55%
    today = date(2026, 12, 18)

    # Book is already 5 bull / 7 bear (-17% net) -> another bearish spread must be blocked!
    ok_bear, _, why_bear = _score_pending_proposal_for_mandate(
        {
            "ticker": "XYZ",
            "sector": "Materials",
            "proposed_structure": {"structure_kind": "put_spread", "direction": "bearish", "consensus_score": -0.80, "legs": LIQUID_PUT_LEGS},
        },
        held_tickers=set(),
        sector_counts={},
        total_open=12,
        prefs=prefs,
        today=today,
        bull_count=5,
        bear_count=7,
    )
    assert not ok_bear
    assert "Bearish cap" in why_bear

    # Bullish trade on same skewed book -> eligible and gets +12 directional balance bonus!
    ok_bull, sc_bull, _ = _score_pending_proposal_for_mandate(
        {
            "ticker": "ABC",
            "sector": "Materials",
            "proposed_structure": {"structure_kind": "call_spread", "direction": "bullish", "consensus_score": 0.72, "legs": LIQUID_CALL_LEGS},
        },
        held_tickers=set(),
        sector_counts={},
        total_open=12,
        prefs=prefs,
        today=today,
        bull_count=5,
        bear_count=7,
    )
    assert ok_bull
    assert sc_bull >= 85.0


def test_live_opra_exit_triggers_60pct_max_profit_and_ignores_phantom_zero_bid_stop() -> None:
    prefs = resolve_portfolio_prefs({"preset": "capital_preservation_alpha"})
    today = date(2026, 12, 18)

    t_winner = {
        "id": "11111111-1111-1111-1111-111111111111",
        "company_id": 1,
        "ticker": "CAT",
        "name": "Caterpillar",
        "sector": "Industrials",
        "structure_kind": "call_spread",
        "direction": "bullish",
        "pct_portfolio_wt": 1.5,
        "live_pct": 95.0,
        "live_r": 0.95,
        "structure_spec": {"legs": LIQUID_CALL_LEGS},
        "options": {
            "has_legs": True,
            "live_quotes_matched": 2,
            "legs_count": 2,
            "pct_of_max_profit": 64.0,
            "legs": [{"live_bid": 7.1}, {"live_bid": 2.2}],
        },
    }
    t_zero_bid = {
        "id": "22222222-2222-2222-2222-222222222222",
        "company_id": 2,
        "ticker": "APTV",
        "name": "Aptiv",
        "sector": "Consumer Discretionary",
        "structure_kind": "put_spread",
        "direction": "bearish",
        "pct_portfolio_wt": 1.5,
        "live_pct": -55.0,
        "live_r": -0.55,
        "structure_spec": {"legs": LIQUID_PUT_LEGS},
        "options": {
            "has_legs": True,
            "live_quotes_matched": 2,
            "legs_count": 2,
            "pct_of_max_profit": -20.0,
            "legs": [{"live_bid": 0.0}, {"live_bid": 0.25}],
        },
    }
    actions, holds, _ = evaluate_holdings_actions(
        [t_winner, t_zero_bid],
        {1: {"consensus_score": 0.70}, 2: {"consensus_score": -0.65}},
        {},
        {},
        prefs,
        today=today,
    )
    act_map = {a["ticker"]: a for a in actions}
    assert "CAT" in act_map
    assert act_map["CAT"]["action"] == "TAKE PROFIT · 60% MAX"
    # Zero-bid ghost quote on APTV must NOT falsely trigger a hard stop!
    assert "APTV" not in act_map
    assert any(h["ticker"] == "APTV" for h in holds)
