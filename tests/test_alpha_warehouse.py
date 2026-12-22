"""Unit tests for Package A/B Alpha Warehouse (Macro Regimes, Earnings Streaks, 13D/G, FTD)."""

from datetime import date

from bfc.ingest.activist_13dg import parse_13dg_cover_text
from bfc.ingest.earnings_history import compute_beat_streaks
from bfc.ingest.macro_history import classify_macro_regime
from bfc.ingest.sec_ftd import recent_ftd_filenames


def test_classify_macro_regime_all_four_buckets():
    r_stress, _ = classify_macro_regime(yield_curve=0.2, hy_oas=6.8, vix=34.0, nfci=0.5, fed_funds=4.5)
    assert r_stress == "credit_stress"

    r_rec, _ = classify_macro_regime(yield_curve=-0.65, hy_oas=4.1, vix=18.0, nfci=-0.1, fed_funds=5.0)
    assert r_rec == "recession_watch"

    r_tight, _ = classify_macro_regime(yield_curve=0.15, hy_oas=3.6, vix=21.0, nfci=-0.1, fed_funds=5.25, fed_funds_1y_ago=3.25)
    assert r_tight == "tightening"

    r_on, _ = classify_macro_regime(yield_curve=0.85, hy_oas=3.1, vix=14.2, nfci=-0.45, fed_funds=3.5, fed_funds_1y_ago=3.75)
    assert r_on == "risk_on"


def test_compute_beat_streaks_tracks_consecutive_beats_and_misses():
    recs = [
        {"reported_date": "2025-04-25", "eps_actual": 1.10, "eps_estimate": 1.00},
        {"reported_date": "2025-07-25", "eps_actual": 1.25, "eps_estimate": 1.20},
        {"reported_date": "2025-10-25", "eps_actual": 1.40, "eps_estimate": 1.30},
        {"reported_date": "2026-01-25", "eps_actual": 1.15, "eps_estimate": 1.35},
    ]
    out = compute_beat_streaks(recs)
    assert [r["beat_streak"] for r in out] == [1, 2, 3, -1]
    assert out[0]["eps_surprise_pct"] == 10.0


def test_parse_13dg_cover_text_extracts_activist_filer_and_pct():
    txt = (
        "SCHEDULE 13D Under the Securities Exchange Act of 1934. "
        "1. NAMES OF REPORTING PERSONS: Elliott Investment Management L.P. "
        "13. PERCENT OF CLASS REPRESENTED BY AMOUNT IN ROW (11): 9.4% "
    )
    meta = parse_13dg_cover_text("SC 13D", txt)
    assert meta["is_activist"] is True
    assert meta["ownership_pct"] == 9.4
    assert meta["filer_name"] and "Elliott" in meta["filer_name"]


def test_recent_ftd_filenames_supports_24_months():
    names = recent_ftd_filenames(today=date(2026, 12, 16), count=48)
    assert len(names) >= 48
    assert names[0] == "cnsfails202612b.zip"
    assert "cnsfails202501a.zip" in names
