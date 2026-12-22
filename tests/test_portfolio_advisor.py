from __future__ import annotations

from datetime import date

from bfc.ops.portfolio_advisor import (
    build_cadence_playbook,
    evaluate_holdings_actions,
    rank_buy_recommendations,
    resolve_portfolio_prefs,
)


def test_resolve_portfolio_prefs_defaults_and_clamps() -> None:
    p = resolve_portfolio_prefs(None)
    assert p["preset"] == "capital_preservation_alpha"
    assert p["target_positions"] == 15
    assert p["max_sector_pct"] == 25.0
    assert p["min_cash_pct"] == 20.0
    assert p["max_risk_per_trade_pct"] == 1.25

    custom = resolve_portfolio_prefs({"preset": "defensive_income", "max_sector_pct": 95, "target_positions": 2})
    assert custom["preset"] == "defensive_income"
    assert custom["max_sector_pct"] == 60.0  # clamped
    assert custom["target_positions"] == 5  # clamped


def test_evaluate_holdings_flags_sector_crowding_flips_stops_and_events() -> None:
    prefs = resolve_portfolio_prefs({"preset": "capital_preservation_alpha"})
    today = date(2026, 12, 18)

    open_trades = [
        # 4 IT names out of 6 = 66.7% IT (> 25% cap!)
        {"id": "t1", "company_id": 1, "ticker": "NVDA", "name": "NVIDIA Corp", "sector": "Information Technology", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": 4.0, "live_r": 0.8},
        {"id": "t2", "company_id": 2, "ticker": "MU", "name": "Micron Tech", "sector": "Information Technology", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": 2.0, "live_r": 0.4},
        {"id": "t3", "company_id": 3, "ticker": "ON", "name": "ON Semi", "sector": "Information Technology", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": -1.0, "live_r": -0.2},
        {"id": "t4", "company_id": 4, "ticker": "WDC", "name": "Western Digital", "sector": "Information Technology", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": -6.0, "live_r": -1.2},
        # Thesis flip on Healthcare long
        {"id": "t5", "company_id": 5, "ticker": "PFE", "name": "Pfizer", "sector": "Healthcare", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": -2.0, "live_r": -0.4},
        # Healthy winner at +2.4R in Financials
        {"id": "t6", "company_id": 6, "ticker": "JPM", "name": "JPMorgan", "sector": "Financials", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": 12.0, "live_r": 2.4},
        # Unhedged Energy holding with earnings in 5d
        {"id": "t7", "company_id": 7, "ticker": "XOM", "name": "Exxon Mobil", "sector": "Energy", "structure_kind": "equity_long", "direction": "bullish", "pct_portfolio_wt": 1.5, "live_pct": 1.0, "live_r": 0.2},
    ]

    live_signals = {
        1: {"consensus_score": 0.72, "desks_reporting": 10, "agreement_ratio": 0.85},
        2: {"consensus_score": 0.65, "desks_reporting": 10, "agreement_ratio": 0.80},
        3: {"consensus_score": 0.45, "desks_reporting": 9, "agreement_ratio": 0.70},
        4: {"consensus_score": 0.42, "desks_reporting": 9, "agreement_ratio": 0.65},
        5: {"consensus_score": -0.40, "desks_reporting": 9, "agreement_ratio": 0.75},  # flipped!
        6: {"consensus_score": 0.60, "desks_reporting": 10, "agreement_ratio": 0.80},
        7: {"consensus_score": 0.62, "desks_reporting": 10, "agreement_ratio": 0.82},
    }
    next_events = {
        7: {"event_type": "earnings", "event_date": date(2026, 12, 23), "title": "Q4 Earnings"},  # 5d away on unhedged equity!
    }

    actions, holds, metrics = evaluate_holdings_actions(open_trades, live_signals, next_events, {}, prefs, today=today)
    act_by_tkr = {a["ticker"]: a["action"] for a in actions}

    assert act_by_tkr["PFE"] == "SELL · THESIS FLIP"
    assert act_by_tkr["WDC"] == "SELL · STOP HIT"
    assert act_by_tkr["JPM"] == "TRIM 50% · LOCK +2R"
    assert act_by_tkr["ON"] == "TRIM / ROTATE · SECTOR CAP"
    assert act_by_tkr["XOM"] == "HEDGE · EVENT RISK"
    assert any(h["ticker"] == "NVDA" for h in holds)
    assert metrics["overweight_sectors"][0]["sector"] == "Information Technology"
    assert metrics["health_score"] < 80


def test_rank_buy_recommendations_avoids_held_and_overweight_sectors() -> None:
    prefs = resolve_portfolio_prefs({"preset": "capital_preservation_alpha"})
    metrics = {
        "open_count": 10,
        "slots_remaining": 5,
        "net_exposure_pct": 65.0,  # Above 55% max -> should boost bearish put_spread hedges too
        "sector_breakdown": [
            {"sector": "Information Technology", "count": 5, "share_pct": 50.0, "over_cap": True, "tickers": ["NVDA"]},
            {"sector": "Financials", "count": 2, "share_pct": 20.0, "over_cap": False, "tickers": ["JPM"]},
        ],
        "overweight_sectors": [{"sector": "Information Technology", "share_pct": 50.0, "cap_pct": 25.0, "count": 5}],
    }
    sell_actions = [{"ticker": "ON", "sector": "Information Technology", "action": "TRIM / ROTATE · SECTOR CAP"}]
    candidates = [
        {"company_id": 1, "ticker": "NVDA", "name": "NVIDIA", "sector": "Information Technology", "consensus_score": 0.80, "desks_reporting": 12, "agreement_ratio": 0.9, "spot_px": 135.0},  # already held -> skip
        {"company_id": 2, "ticker": "AMD", "name": "AMD", "sector": "Information Technology", "consensus_score": 0.78, "desks_reporting": 12, "agreement_ratio": 0.9, "spot_px": 140.0},  # IT overweight -> skip!
        {"company_id": 3, "ticker": "UNH", "name": "UnitedHealth", "sector": "Healthcare", "consensus_score": 0.68, "desks_reporting": 11, "agreement_ratio": 0.82, "spot_px": 510.0, "iv30_pct": 26.0},
        {"company_id": 4, "ticker": "XOM", "name": "Exxon Mobil", "sector": "Energy", "consensus_score": 0.62, "desks_reporting": 10, "agreement_ratio": 0.80, "spot_px": 118.0, "iv30_pct": 24.0},
        {"company_id": 5, "ticker": "COST", "name": "Costco", "sector": "Consumer Staples", "consensus_score": -0.64, "desks_reporting": 10, "agreement_ratio": 0.78, "spot_px": 920.0, "iv30_pct": 28.0},
    ]

    buys = rank_buy_recommendations(candidates, {"NVDA"}, metrics, sell_actions, prefs, today=date(2026, 12, 18))
    tickers = [b["ticker"] for b in buys]
    assert "NVDA" not in tickers
    assert "AMD" not in tickers  # IT is over 25% cap!
    assert set(tickers) == {"UNH", "XOM", "COST"}

    cost_rec = next(b for b in buys if b["ticker"] == "COST")
    assert cost_rec["recommended_structure"] == "put_spread"  # defined-risk bearish hedge!
    assert cost_rec["swap_suggestion"] is not None

    pb = build_cadence_playbook(prefs, metrics, sell_count=1)
    assert len(pb["rules"]) == 5
    assert "trim/exit" in pb["next_action_headline"].lower()
