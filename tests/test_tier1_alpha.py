"""Unit tests for Tier-1 alpha dataset parsers (SEC 8-K, CFTC COT, 10-K Debt Walls, FMP Segments)."""

from __future__ import annotations

from bfc.ingest.events_8k_fda import classify_8k_items
from bfc.ingest.positioning_finra_cftc import _compute_percentile_rank
from bfc.ingest.segments_debt_wall import _summarize_segments, parse_debt_maturity_schedule


def test_classify_8k_detects_cfo_departure_and_fda_crl() -> None:
    cat, sev, _ = classify_8k_items(["5.02"], "On December 12, the Chief Financial Officer resigned effective immediately.")
    assert cat == "exec_turnover"
    assert sev == "critical"

    cat2, sev2, _ = classify_8k_items(["8.01"], "The company received a Complete Response Letter from the FDA regarding its NDA.")
    assert cat2 == "fda_clinical"
    assert sev2 == "critical"


def test_parse_debt_maturity_schedule_extracts_near_term_wall() -> None:
    sample_10k = (
        "Note 11 — Debt. " * 25
        + "Aggregate maturities of long-term debt as of December 31, 2025 (in millions) were as follows:\n"
        + "2026   $1,200\n"
        + "2027   $2,400\n"
        + "2028   $1,500\n"
        + "2029   $900\n"
        + "2030   $800\n"
        + "Thereafter  $1,200\n"
    )
    res = parse_debt_maturity_schedule(sample_10k, filing_year=2026)
    assert res is not None
    assert res["unit_scale"] == "millions"
    assert res["total_scheduled_usd"] == 8_000_000_000.0
    assert res["due_24m_usd"] == 3_600_000_000.0
    assert res["pct_due_within_24m"] == 45.0
    assert res["near_term_wall_flag"] is True


def test_summarize_geographic_segments_detects_china_and_us_exposure() -> None:
    summ = _summarize_segments({"United States": 48_000, "China": 18_000, "Taiwan": 14_000, "Other": 20_000}, "geographic")
    assert summ["china_pct"] == 18.0
    assert summ["us_pct"] == 48.0
    assert summ["top_name"] == "United States"
    assert summ["top_pct"] == 48.0


def test_cftc_percentile_rank_bounds() -> None:
    win = [float(i) for i in range(-10, 11)]
    assert _compute_percentile_rank(10.0, win) == 100.0
    assert _compute_percentile_rank(-10.0, win) < 10.0
    assert _compute_percentile_rank(0.0, [1.0, 2.0]) is None
