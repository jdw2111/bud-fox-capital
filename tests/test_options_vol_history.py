"""Unit tests for Black-Scholes IV solver, rolling HV, and volatility regime classification."""

from datetime import date, timedelta
import math

from bfc.ops.options_vol_history import (
    _build_gamma_and_flow_radar,
    _build_long_dated_analysis,
    _classify_vol_regime,
    bs_greeks,
    bs_price,
    compute_rank_and_percentile,
    compute_rolling_hv,
    solve_bs_implied_vol,
)
from bfc.ops.tradelab import compute_custom_strategy_payoff


def test_bs_price_and_implied_vol_roundtrip_call_and_put():
    spot, strike, t, rate, true_vol = 135.0, 140.0, 35.0 / 365.0, 0.045, 0.52
    c_px = bs_price(spot, strike, t, rate, true_vol, "C")
    p_px = bs_price(spot, strike, t, rate, true_vol, "P")
    assert c_px > 0 and p_px > 0
    # Put-call parity check: C - P == S - K * exp(-rT)
    assert abs((c_px - p_px) - (spot - strike * math.exp(-rate * t))) < 1e-6

    solved_c = solve_bs_implied_vol(c_px, spot, strike, t, rate, "C")
    solved_p = solve_bs_implied_vol(p_px, spot, strike, t, rate, "P")
    assert solved_c is not None and abs(solved_c - true_vol) < 1e-4
    assert solved_p is not None and abs(solved_p - true_vol) < 1e-4


def test_bs_implied_vol_rejects_below_intrinsic_or_invalid():
    # Deep ITM call priced below intrinsic must return None
    assert solve_bs_implied_vol(5.0, 150.0, 100.0, 30.0 / 365.0, 0.045, "C") is None
    assert solve_bs_implied_vol(0.0, 100.0, 100.0, 30.0 / 365.0, 0.045, "C") is None
    assert solve_bs_implied_vol(2.5, 100.0, 100.0, 0.0, 0.045, "C") is None


def test_rolling_hv_and_rank_percentile():
    # Alternating +/-1% daily log returns -> annualized HV ~= sqrt(252) * 0.01 * sqrt(n/(n-1)) ~= 16%
    closes = [100.0]
    for i in range(40):
        closes.append(closes[-1] * math.exp(0.01 if i % 2 == 0 else -0.01))
    hv20 = compute_rolling_hv(closes, 20)
    assert hv20[0] is None and hv20[19] is None
    assert hv20[-1] is not None and 15.0 <= hv20[-1] <= 17.5

    rank, pctile = compute_rank_and_percentile(45.0, [20.0, 30.0, 40.0, 50.0, 60.0])
    assert rank == 62.5
    assert pctile == 60.0


def test_classify_vol_regime_rich_cheap_backwardation_fair():
    r_rich = _classify_vol_regime(iv30_pct=55.0, hv30_pct=35.0, iv_rank=82.0, term_slope_pct=-1.0)
    r_cheap = _classify_vol_regime(iv30_pct=24.0, hv30_pct=34.0, iv_rank=15.0, term_slope_pct=-2.0)
    r_back = _classify_vol_regime(iv30_pct=65.0, hv30_pct=40.0, iv_rank=75.0, term_slope_pct=9.5)
    r_fair = _classify_vol_regime(iv30_pct=38.0, hv30_pct=36.0, iv_rank=48.0, term_slope_pct=-1.0)
    assert r_rich[0] == "RICH_VOL" and len(r_rich[2]) >= 2
    assert r_cheap[0] == "CHEAP_VOL" and any(e["preset"] == "leaps_call" for e in r_cheap[2])
    assert r_back[0] == "BACKWARDATION" and any(e["preset"] == "calendar_spread" for e in r_back[2])
    assert r_fair[0] == "FAIR_VOL" and len(r_fair[2]) >= 2


def test_bs_greeks_parity_and_signs():
    spot, strike, t, rate, vol = 150.0, 150.0, 180.0 / 365.0, 0.045, 0.40
    cg = bs_greeks(spot, strike, t, rate, vol, "C")
    pg = bs_greeks(spot, strike, t, rate, vol, "P")
    # Put-call delta parity: delta_C - delta_P == 1.0
    assert abs((cg["delta"] - pg["delta"]) - 1.0) < 1e-3
    assert cg["gamma"] > 0 and abs(cg["gamma"] - pg["gamma"]) < 1e-5
    assert cg["vega_per_1pct"] > 0 and abs(cg["vega_per_1pct"] - pg["vega_per_1pct"]) < 1e-3
    assert cg["theta_per_day"] < 0


def test_long_dated_leaps_pmcc_and_calendar_analysis():
    today = date.today()
    exp30 = today + timedelta(days=32)
    exp120 = today + timedelta(days=120)
    exp340 = today + timedelta(days=340)
    spot = 100.0
    rf = 0.045

    def _mk(exp, k, right, iv, oi=1200, vol=400):
        dte = (exp - today).days
        px = bs_price(spot, k, dte / 365.0, rf, iv, right)
        return {
            "expiry_date": exp,
            "strike": k,
            "option_right": right,
            "iv": iv,
            "delta": None,
            "gamma": None,
            "theta": None,
            "vega": None,
            "bid": round(px * 0.98, 2),
            "ask": round(px * 1.02, 2),
            "last_px": round(px, 2),
            "volume": vol,
            "open_interest": oi,
        }

    chain = [
        _mk(exp30, 100.0, "C", 0.48),
        _mk(exp30, 100.0, "P", 0.48),
        _mk(exp30, 107.0, "C", 0.46),
        _mk(exp120, 100.0, "C", 0.38),
        _mk(exp120, 100.0, "P", 0.38),
        _mk(exp340, 75.0, "C", 0.35),
        _mk(exp340, 100.0, "C", 0.35),
        _mk(exp340, 100.0, "P", 0.35),
    ]
    res = _build_long_dated_analysis(chain, spot=spot, hv30=36.0, hv60=38.0, hv252=40.0, rf_rate=rf, today_d=today)
    assert res["has_leaps"] is True
    assert len(res["horizons"]) == 3
    leaps_h = [h for h in res["horizons"] if h["dte"] >= 250][0]
    assert leaps_h["leaps"] is not None
    assert leaps_h["leaps"]["leverage_x"] > 2.0
    assert leaps_h["leaps"]["annual_carry_pct"] > 0
    assert res["pmcc"] is not None and res["pmcc"]["monthly_income_yield_pct"] > 0
    assert res["calendar"] is not None and res["calendar"]["favorable"] is True  # 48% front > 38% back


def test_gamma_squeeze_and_unusual_flow_radar():
    today = date.today()
    exp20 = today + timedelta(days=20)
    exp300 = today + timedelta(days=300)
    spot = 100.0
    rf = 0.045
    chain = [
        {
            "expiry_date": exp20, "strike": 105.0, "option_right": "C", "iv": 0.45,
            "delta": None, "gamma": None, "theta": None, "vega": None,
            "bid": 2.1, "ask": 2.3, "last_px": 2.2, "volume": 6500, "open_interest": 3500,
        },
        {
            "expiry_date": exp20, "strike": 95.0, "option_right": "P", "iv": 0.46,
            "delta": None, "gamma": None, "theta": None, "vega": None,
            "bid": 1.8, "ask": 2.0, "last_px": 1.9, "volume": 1200, "open_interest": 2200,
        },
        {
            "expiry_date": exp300, "strike": 85.0, "option_right": "C", "iv": 0.36,
            "delta": None, "gamma": None, "theta": None, "vega": None,
            "bid": 22.0, "ask": 22.6, "last_px": 22.3, "volume": 350, "open_interest": 400,
        },
    ]
    gf = _build_gamma_and_flow_radar(
        chain, spot=spot, short_vol_ratio_pct=56.0, short_vol_zscore=1.8, rf_rate=rf, today_d=today
    )
    assert gf["available"] is True
    assert gf["call_wall_strike"] == 105.0
    assert gf["put_wall_strike"] == 95.0
    assert gf["squeeze_risk"] == "HIGH"
    assert gf["flow_bias"] == "BULLISH FLOW"
    tags = {c["tag"] for c in gf["top_contracts"]}
    assert "FRESH SWEEP" in tags
    assert "LEAPS BLOCK" in tags


def test_tradelab_multi_expiry_pmcc_and_leaps_greeks():
    today = date.today()
    exp30 = (today + timedelta(days=30)).isoformat()
    exp330 = (today + timedelta(days=330)).isoformat()
    spot = 100.0
    long_mid = bs_price(spot, 80.0, 330.0 / 365.0, 0.045, 0.36, "C")
    short_mid = bs_price(spot, 108.0, 30.0 / 365.0, 0.045, 0.42, "C")

    res = compute_custom_strategy_payoff(
        spot,
        [
            {"side": "BUY", "right": "C", "strike": 80.0, "expiry": exp330, "mid": round(long_mid, 2), "iv": 36.0},
            {"side": "SELL", "right": "C", "strike": 108.0, "expiry": exp30, "mid": round(short_mid, 2), "iv": 42.0},
        ],
    )
    assert res["is_multi_expiry"] is True
    assert res["eval_expiry"] == exp30
    assert res["greeks"]["net_delta"] > 30.0
    assert res["greeks"]["effective_leverage_x"] > 2.0
    assert len(res["curve"]) >= 45
