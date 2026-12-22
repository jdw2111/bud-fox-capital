"""Unit tests for 10Y GAAP financials analytics, peer shadow bands, organic/M&A attribution & multiple verdicts."""

from datetime import date

from bfc.ops.financials_analytics import (
    _derive_quarterly_rows,
    classify_market_verdict,
    classify_organic_ma,
    compute_peer_band,
    extract_organic_disclosures,
)


def test_compute_peer_band_iqr_and_outlier_clipping():
    vals = [10.0, 20.0, 30.0, 40.0, 50.0, 999.0]  # 999 clipped
    band = compute_peer_band(vals, lo_clip=0.0, hi_clip=100.0)
    assert band is not None
    assert band["n"] == 5
    assert band["min"] == 10.0
    assert band["p25"] == 20.0
    assert band["median"] == 30.0
    assert band["p75"] == 40.0
    assert band["max"] == 50.0


def test_classify_organic_vs_inorganic_ma():
    org = classify_organic_ma(
        acquisitions_cash_usd=20e6,
        goodwill_usd=1.05e9,
        prev_goodwill_usd=1.00e9,
        prev_revenue_usd=10e9,
    )
    assert org["tag"] == "ORGANIC"

    assisted = classify_organic_ma(
        acquisitions_cash_usd=800e6,
        goodwill_usd=1.6e9,
        prev_goodwill_usd=1.0e9,
        prev_revenue_usd=10e9,
    )
    assert assisted["tag"] == "M&A-ASSISTED"

    heavy = classify_organic_ma(
        acquisitions_cash_usd=4.5e9,
        goodwill_usd=5.0e9,
        prev_goodwill_usd=1.0e9,
        prev_revenue_usd=10e9,
    )
    assert heavy["tag"] == "HEAVY M&A"


def test_classify_market_verdict_rewarded_punished_showme():
    assert classify_market_verdict(rev_surprise_pct=5.2, eps_surprise_pct=8.0, pe_yoy_pct=18.0, ps_yoy_pct=22.0)[0] == "REWARDED"
    assert classify_market_verdict(rev_surprise_pct=-4.1, eps_surprise_pct=-6.5, pe_yoy_pct=-24.0, ps_yoy_pct=-19.0)[0] == "PUNISHED"
    assert classify_market_verdict(rev_surprise_pct=4.0, eps_surprise_pct=7.0, pe_yoy_pct=-18.0, ps_yoy_pct=-12.0)[0] == "SHOW_ME"
    assert classify_market_verdict(rev_surprise_pct=0.2, eps_surprise_pct=0.5, pe_yoy_pct=15.0, ps_yoy_pct=12.0)[0] == "RERATED_AHEAD"


def test_extract_organic_disclosures_from_filings_and_transcripts():
    filings = [
        {
            "form_type": "10-K",
            "filing_date": "2026-02-20",
            "full_text": "During fiscal 2025, organic revenue growth was 11.4% excluding currency impacts. Acquisitions contributed $1.8 billion to total net sales.",
        }
    ]
    out = extract_organic_disclosures(filings, [])
    assert len(out) == 2
    assert {x["kind"] for x in out} == {"ORGANIC GROWTH", "M&A CONTRIBUTION"}


def test_derive_quarterly_rows_synthesizes_standalone_q4():
    raw = [
        {"period_end": date(2025, 4, 27), "fiscal_period": "Q1", "form_type": "10-Q", "revenue_usd": 44e9, "gross_profit_usd": 27e9, "operating_income_usd": 22e9, "net_income_usd": 19e9, "eps_diluted": 0.76, "free_cash_flow_usd": 15e9},
        {"period_end": date(2025, 7, 27), "fiscal_period": "Q2", "form_type": "10-Q", "revenue_usd": 47e9, "gross_profit_usd": 34e9, "operating_income_usd": 28e9, "net_income_usd": 26e9, "eps_diluted": 1.08, "free_cash_flow_usd": 20e9},
        {"period_end": date(2025, 10, 26), "fiscal_period": "Q3", "form_type": "10-Q", "revenue_usd": 57e9, "gross_profit_usd": 42e9, "operating_income_usd": 36e9, "net_income_usd": 32e9, "eps_diluted": 1.30, "free_cash_flow_usd": 25e9},
    ]
    fy = [
        {"period_end": date(2026, 1, 25), "fiscal_period": "FY", "form_type": "10-K", "revenue_usd": 216e9, "gross_profit_usd": 153e9, "operating_income_usd": 130e9, "net_income_usd": 120e9, "eps_diluted": 4.90, "free_cash_flow_usd": 90e9},
    ]
    qs = _derive_quarterly_rows(raw, fy)
    assert len(qs) == 4
    q4 = qs[-1]
    assert q4["fiscal_period"] == "Q4"
    assert q4["derived_q4"] is True
    assert q4["revenue_usd"] == 68e9
