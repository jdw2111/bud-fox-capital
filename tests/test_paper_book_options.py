"""Unit tests for live OPRA options marking, Black-Scholes Greeks, and breakeven gauges."""

from __future__ import annotations

from datetime import date

from bfc.ops.performance import (
    bs_implied_vol,
    bs_option_greeks,
    evaluate_option_position,
)


def test_bs_greeks_and_iv_roundtrip() -> None:
    g = bs_option_greeks(spot=100.0, strike=100.0, t_years=30 / 365.0, iv=0.32, right="C")
    assert 0.45 < g["delta"] < 0.60
    assert g["theta_day"] < 0
    assert g["vega"] > 0
    iv_back = bs_implied_vol(g["price"], spot=100.0, strike=100.0, t_years=30 / 365.0, right="C")
    assert iv_back is not None
    assert abs(iv_back - 0.32) < 0.005


def test_evaluate_bear_put_spread_with_live_opra_and_catalyst() -> None:
    trade = {
        "company_id": 42,
        "ticker": "BALL",
        "structure_kind": "put_spread",
        "direction": "bearish",
        "entry_px": 62.73,
        "pct_portfolio_wt": 1.5,
        "private_notional_usd": 1500.0,
        "opened_at": "2026-12-17T16:11:00+00:00",
        "structure_spec": {
            "legs": [
                {"side": "BUY", "right": "PUT", "strike": 62.5, "expiry": "2027-01-15", "mid": 1.65, "oi": 47},
                {"side": "SELL", "right": "PUT", "strike": 57.5, "expiry": "2027-01-15", "mid": 0.41, "oi": 83},
            ]
        },
    }
    chain = {
        (42, "2027-01-15", 62.5, "P"): {
            "bid": 2.40,
            "ask": 2.60,
            "last_price": 2.50,
            "open_interest": 60,
            "iv": 0.30,
            "delta": None,
            "gamma": None,
            "theta": None,
            "vega": None,
            "ts": "2026-12-18T17:00:00+00:00",
        },
        (42, "2027-01-15", 57.5, "P"): {
            "bid": 0.45,
            "ask": 0.55,
            "last_price": 0.50,
            "open_interest": 90,
            "iv": 0.32,
            "delta": None,
            "gamma": None,
            "theta": None,
            "vega": None,
            "ts": "2026-12-18T17:00:00+00:00",
        },
    }
    events = [{"event_type": "earnings", "event_date": date(2027, 1, 10), "title": "Q4 Earnings"}]
    res = evaluate_option_position(trade, spot_px=60.50, chain_lookup=chain, upcoming_events=events, today_et=date(2026, 12, 18))
    assert res is not None
    assert res["has_legs"] is True
    assert res["entry_net_px"] == 1.24
    assert res["live_net_px"] == 2.00
    assert res["option_pnl_ps"] == 0.76
    assert res["option_return_pct"] > 60.0
    assert res["breakeven"] == 61.26
    assert res["zone_status"] == "profit"
    assert res["dte"] == 28
    assert res["net_delta"] < 0
    assert res["catalyst_before_expiry"] is not None
    assert any("Pre-Exp" in s["label"] for s in res["signals"])


def test_evaluate_legacy_spread_without_legs() -> None:
    trade = {
        "company_id": 99,
        "ticker": "LEN",
        "structure_kind": "put_spread",
        "direction": "bearish",
        "entry_px": 66.8,
        "structure_spec": {"legs": []},
    }
    res = evaluate_option_position(trade, spot_px=65.0, chain_lookup={}, today_et=date(2026, 12, 18))
    assert res is not None
    assert res["has_legs"] is False
    assert res["legacy_unstructured"] is True
