"""Unit tests for the concise 19-Desk Market Views aggregator."""

from bfc.ops.performance import (
    _concise_sentence,
    build_desk_market_rationale,
    classify_market_stance,
)


def test_classify_market_stance_thresholds() -> None:
    assert classify_market_stance(52.0) == "BULLISH"
    assert classify_market_stance(18.5) == "LEAN BULL"
    assert classify_market_stance(4.0) == "MIXED"
    assert classify_market_stance(-20.0) == "LEAN BEAR"
    assert classify_market_stance(-48.0) == "BEARISH"


def test_concise_sentence_extracts_clean_first_sentence() -> None:
    s = "NVDA trades below its 50D SMA on heavy distribution volume. Second sentence should be dropped."
    assert _concise_sentence(s) == "NVDA trades below its 50D SMA on heavy distribution volume."
    long_s = "Word " * 60
    clipped = _concise_sentence(long_s, max_len=60)
    assert len(clipped) <= 60 and clipped.endswith("…")


def test_build_desk_market_rationale_includes_macro_and_sectors() -> None:
    r_macro = build_desk_market_rationale(
        desk_code="macro_rates",
        stance_label="BEARISH",
        total_calls=120,
        bull_pct=12.0,
        bear_pct=78.0,
        avg_conf=0.68,
        strongest_sector=None,
        weakest_sector=None,
        macro_metrics={
            "DGS10": {"value": 4.55},
            "T10Y2Y": {"value": 0.28},
            "VIXCLS": {"value": 24.1},
        },
    )
    assert "78% bear" in r_macro
    assert "10Y at 4.55%" in r_macro
    assert "VIX 24.1" in r_macro

    r_tech = build_desk_market_rationale(
        desk_code="technicals",
        stance_label="LEAN BEAR",
        total_calls=200,
        bull_pct=25.0,
        bear_pct=62.0,
        avg_conf=0.64,
        strongest_sector=("Industrials", 14.0),
        weakest_sector=("Information Technology", -55.0),
        macro_metrics={},
    )
    assert "Industrials (+14)" in r_tech
    assert "Information Technology (-55)" in r_tech


def test_horizon_bucket_and_flip_history_summary() -> None:
    from bfc.ops.performance import classify_horizon_bucket, summarize_desk_flip_history

    assert classify_horizon_bucket(30)[0] == "short"
    assert classify_horizon_bucket(60)[0] == "medium"
    assert classify_horizon_bucket(164)[0] == "long"

    daily = [
        {"date": "2026-12-13", "net_score": 25.0, "calls": 400},   # bullish
        {"date": "2026-12-14", "net_score": 5.0, "calls": 410},    # mixed (flip 1)
        {"date": "2026-12-15", "net_score": -22.0, "calls": 420},  # bearish (flip 2)
        {"date": "2026-12-16", "net_score": -30.0, "calls": 430},  # bearish (streak 2)
    ]
    hist = summarize_desk_flip_history(
        daily,
        ticker_transitions={"pairs": 200, "polarity_flips": 68, "stance_changes": 95},
    )
    assert hist["days_tracked"] == 4
    assert hist["desk_flips"] == 2
    assert hist["current_streak_days"] == 2
    assert hist["current_streak_stance"] == "bearish"
    assert hist["last_flip"] == {"date": "2026-12-15", "from": "mixed", "to": "bearish"}
    assert hist["ticker_polarity_flip_pct"] == 34.0
    assert hist["turnover_label"] == "Fast-Flipping"

    steady = summarize_desk_flip_history(
        [{"date": "2026-12-16", "net_score": 18.0, "calls": 300}],
        ticker_transitions={"pairs": 150, "polarity_flips": 12, "stance_changes": 20},
    )
    assert steady["turnover_label"] == "Steady"
    assert steady["desk_flips"] == 0


def test_market_overview_narrative_and_returns() -> None:
    from bfc.ops.market_overview import build_market_narrative, compute_return_pct

    assert compute_return_pct(110.0, 100.0) == 10.0
    assert compute_return_pct(95.0, 100.0) == -5.0
    assert compute_return_pct(100.0, 0.0) is None

    nar = build_market_narrative(
        tape_by_ticker={"SPY": {"ret_1d": 1.85}, "QQQ": {"ret_1d": 2.40}, "IWM": {"ret_1d": 1.10}},
        breadth={"adv_pct": 76.4, "above_200d_pct": 61.2},
        sectors=[
            {"name": "Technology", "ret_1d": 2.8},
            {"name": "Comm. Services", "ret_1d": 2.1},
            {"name": "Energy", "ret_1d": -0.6},
        ],
        themes=[
            {"name": "AI & Hyperscale Compute", "ret_1d": 3.2, "ret_1m": 8.4},
            {"name": "Enterprise Cloud & Cybersecurity", "ret_1d": 2.5, "ret_1m": 5.1},
            {"name": "Crypto & Digital Asset Ecosystem", "ret_1d": -1.4, "ret_1m": -4.0},
        ],
        macro={"regime_label_human": "Late-Cycle Credit Widening", "hy_oas_pct": 3.91, "hy_oas_chg_60d": 1.18, "vix": 16.5, "dgs10": 4.25},
        cftc_extremes=[{"contract_code": "GOLD", "pctile_3y": 94.0}],
    )
    assert nar["headline"] == "Broad Risk-On Rally"
    assert len(nar["bullets"]) == 3
    assert "SPY +1.85%" in nar["bullets"][0]["text"]
    assert "AI & Hyperscale Compute" in nar["bullets"][1]["text"]
    assert "GOLD at 94th" in nar["bullets"][2]["text"]
