from bfc.agents.tools import get_allowed_evidence_domains
from bfc.ops.consensus_hurdle import (
    classify_industry_archetype,
    compute_consensus_hurdle_bridge,
    extract_industry_kpi_snippets,
)


def test_industry_archetype_classification():
    assert classify_industry_archetype("Information Technology", "Semiconductors", "NVIDIA") == "semis_hardware"
    assert classify_industry_archetype("Information Technology", "Application Software", "Workday") == "saas_cloud"
    assert classify_industry_archetype("Consumer Discretionary", "Specialty Retail", "Williams-Sonoma") == "retail_consumer"
    assert classify_industry_archetype("Financials", "Diversified Banks", "JPMorgan Chase") == "banks_financials"
    assert classify_industry_archetype("Healthcare", "Biotechnology", "Madrigal") == "biotech_pharma"
    assert classify_industry_archetype("Energy", "Oil & Gas Exploration", "APA Corp") == "energy_materials"
    assert classify_industry_archetype("Industrials", "Aerospace & Defense", "GE Vernova") == "industrials_aero"
    assert classify_industry_archetype("Real Estate", "Telecom Tower REITs", "American Tower") == "reits_utilities"


def test_extract_industry_kpi_snippets_finds_hard_numeric_drivers():
    texts = [
        (
            "Q3 2026 Call",
            "Please refer to our forward-looking statements safe harbor in our Form 10-K. "
            "Net revenue retention remained strong at 118% in Q3 while cRPO grew 22% year-over-year to $4.8 billion. "
            "We added 420 enterprise customers with ARR exceeding $100,000 during the quarter.",
        )
    ]
    snips = extract_industry_kpi_snippets("saas_cloud", texts, max_items=4)
    assert len(snips) >= 2
    assert any("118%" in s["quote"] for s in snips)
    assert all("safe harbor" not in s["quote"].lower() for s in snips)


def test_consensus_hurdle_flags_stretched_hockey_stick_vs_beatable_bar():
    # Stretched case: 3Y CAGR ~4%, consensus demands +18% rev growth, +340 bps EBITDA expansion, 80% incremental margin
    fy_hist = [
        {"period_end": "2023-12-31", "revenue_usd": 10.0e9, "operating_income_usd": 1.4e9, "net_income_usd": 1.0e9, "eps_diluted": 2.0, "free_cash_flow_usd": 0.9e9, "shares_diluted": 500e6},
        {"period_end": "2024-12-31", "revenue_usd": 10.4e9, "operating_income_usd": 1.48e9, "net_income_usd": 1.05e9, "eps_diluted": 2.1, "free_cash_flow_usd": 0.95e9, "shares_diluted": 500e6},
        {"period_end": "2025-12-31", "revenue_usd": 10.8e9, "operating_income_usd": 1.54e9, "net_income_usd": 1.10e9, "eps_diluted": 2.2, "free_cash_flow_usd": 1.0e9, "shares_diluted": 500e6},
        {"period_end": "2026-12-31", "revenue_usd": 11.2e9, "operating_income_usd": 1.60e9, "net_income_usd": 1.15e9, "eps_diluted": 2.3, "free_cash_flow_usd": 1.05e9, "shares_diluted": 500e6},
    ]
    stretched_fwd = [
        {"fiscal_end": "2027-12-31", "rev_avg": 13.0e9, "ebitda_avg": 2.34e9, "eps_avg": 2.80, "num_analysts_eps": 20},
        {"fiscal_end": "2028-12-31", "rev_avg": 15.6e9, "ebitda_avg": 4.42e9, "eps_avg": 4.20, "num_analysts_eps": 16},
    ]
    res_s = compute_consensus_hurdle_bridge(
        ticker="HOCK",
        sector="Industrials",
        industry="Machinery",
        fy_rows=fy_hist,
        forward_estimates=stretched_fwd,
        segments=[{"segment_type": "product", "top_segment_name": "Core Equipment", "top_segment_pct": 65.0}],
    )
    assert res_s["hurdle_realism"] == "Stretched / Hockey-Stick"
    assert res_s["hurdle_difficulty_score"] >= 74.0
    assert res_s["consensus_hurdles"]["margin_shift_fy1_to_fy2_bps"] >= 250
    assert res_s["segment_mix_check"]["rest_growth_if_top_halves_pct"] > res_s["consensus_hurdles"]["fwd_2y_rev_cagr_pct"]

    # Conservative/Beatable case: fast historical compounder where Street bakes in sharp deceleration & margin compression
    fy_fast = [
        {"period_end": "2023-12-31", "revenue_usd": 5.0e9, "operating_income_usd": 1.0e9, "net_income_usd": 0.8e9, "eps_diluted": 1.6},
        {"period_end": "2024-12-31", "revenue_usd": 6.5e9, "operating_income_usd": 1.4e9, "net_income_usd": 1.1e9, "eps_diluted": 2.2},
        {"period_end": "2025-12-31", "revenue_usd": 8.2e9, "operating_income_usd": 1.9e9, "net_income_usd": 1.5e9, "eps_diluted": 3.0},
        {"period_end": "2026-12-31", "revenue_usd": 10.0e9, "operating_income_usd": 2.4e9, "net_income_usd": 1.9e9, "eps_diluted": 3.8},
    ]
    easy_fwd = [
        {"fiscal_end": "2027-12-31", "rev_avg": 10.8e9, "ebitda_avg": 2.81e9, "eps_avg": 4.00, "num_analysts_eps": 25},
        {"fiscal_end": "2028-12-31", "rev_avg": 11.4e9, "ebitda_avg": 2.85e9, "eps_avg": 4.10, "num_analysts_eps": 20},
    ]
    res_e = compute_consensus_hurdle_bridge(
        ticker="BEAT",
        sector="Information Technology",
        industry="Application Software",
        fy_rows=fy_fast,
        forward_estimates=easy_fwd,
    )
    assert res_e["hurdle_realism"] == "Conservative / Beatable"
    assert res_e["hurdle_difficulty_score"] < 36.0


def test_consensus_hurdle_respects_strict_information_walls():
    assert "consensus_hurdle" in get_allowed_evidence_domains("fundamentals")
    assert "consensus_hurdle" in get_allowed_evidence_domains("bear_critic")
    assert "consensus_hurdle" not in get_allowed_evidence_domains("technicals")
    assert "consensus_hurdle" not in get_allowed_evidence_domains("options_vol")
    assert "consensus_hurdle" not in get_allowed_evidence_domains("sentiment_news")
