"""Unit tests for the Regional Bank Alpha Sleeve:
  - FDIC Call Report deterministic scorer (`score_bank_call_report`)
  - Industry-filtered specialist desk selection (`bank_credit_nim` fires ONLY on banks)
  - 3-Lab Router + Price-Preflight Gate with `bank_credit_nim`
"""

from __future__ import annotations

from bfc.agents.planner import DeskSpec, select_eligible_desks
from bfc.agents.tools import DESK_EVIDENCE_DOMAINS
from bfc.config import Settings
from bfc.ingest.fdic_banks import score_bank_call_report
from bfc.llm.router import LLMRouter


def test_fortress_regional_bank_scores_strongly_bullish() -> None:
    q0 = {
        "report_date": "2026-09-30",
        "nim_pct": 3.85,
        "rotce_pct": 17.5,
        "efficiency_ratio_pct": 51.0,
        "cet1_pct": 13.2,
        "npl_pct": 0.28,
        "nco_pct": 0.08,
        "reserve_coverage_pct": 240.0,
        "cre_to_tier1_pct": 165.0,
        "uninsured_dep_pct": 24.0,
        "loan_to_dep_pct": 78.0,
        "tce_usd": 4_000_000_000,
    }
    q1 = {"nim_pct": 3.74, "npl_pct": 0.38}
    # Cheap P/TBV = 1.15x vs fair ~1.67x (17.5% ROTCE)
    res = score_bank_call_report(q0, q1, market_cap_usd=4_600_000_000)
    assert res["bank_score"] >= 0.70
    assert res["p_tbv"] == 1.15
    assert res["nim_qoq_bps"] == 11.0
    assert res["risk_flags"] == []
    assert "P/TBV 1.15x" in res["bank_note"]
    assert "NIM 3.85%" in res["bank_note"]


def test_cre_stressed_bank_scores_strongly_bearish() -> None:
    q0 = {
        "report_date": "2026-09-30",
        "nim_pct": 2.40,
        "rotce_pct": 6.2,
        "efficiency_ratio_pct": 74.0,
        "cet1_pct": 9.4,
        "npl_pct": 1.45,
        "nco_pct": 0.72,
        "reserve_coverage_pct": 85.0,
        "cre_to_tier1_pct": 395.0,
        "uninsured_dep_pct": 56.0,
        "loan_to_dep_pct": 102.0,
        "tce_usd": 2_000_000_000,
    }
    q1 = {"nim_pct": 2.52, "npl_pct": 1.25}
    res = score_bank_call_report(q0, q1, market_cap_usd=2_300_000_000)
    assert res["bank_score"] <= -0.75
    assert len(res["risk_flags"]) >= 4
    assert any("CRE/T1" in f for f in res["risk_flags"])
    assert any("Uninsured" in f for f in res["risk_flags"])


def test_bank_credit_nim_desk_fires_only_on_banks_not_insurers() -> None:
    specs = [
        DeskSpec(code="fundamentals", category="fundamental_credit", sector_filter=None, model_tier="reasoning", is_mandatory=False, enabled=True),
        DeskSpec(
            code="bank_credit_nim",
            category="domain_conditional",
            sector_filter=["Financials"],
            industry_filter=["Regional Banks", "Diversified Banks"],
            model_tier="reasoning",
            is_mandatory=False,
            enabled=True,
        ),
    ]
    reg_bank = [d.code for d in select_eligible_desks(specs, "Financials", "Regional Banks")]
    div_bank = [d.code for d in select_eligible_desks(specs, "Financials", "Diversified Banks")]
    insurer = [d.code for d in select_eligible_desks(specs, "Financials", "Property & Casualty Insurance")]
    tech = [d.code for d in select_eligible_desks(specs, "Information Technology", "Semiconductors")]

    assert "bank_credit_nim" in reg_bank
    assert "bank_credit_nim" in div_bank
    assert "bank_credit_nim" not in insurer
    assert "bank_credit_nim" not in tech


def test_bank_credit_nim_information_wall_and_router() -> None:
    assert "bank_call_reports" in DESK_EVIDENCE_DOMAINS["bank_credit_nim"]
    assert "options_chain" not in DESK_EVIDENCE_DOMAINS["bank_credit_nim"]
    assert "bank_call_reports" in DESK_EVIDENCE_DOMAINS["bear_critic"]

    r = LLMRouter(Settings(openrouter_api_key="or-test"))
    assert r._provider_chain("reasoning", desk_code="bank_credit_nim", high_priority=False)[0] == (
        "openrouter",
        "deepseek/deepseek-v4.1-flash-1214",
    )
    assert r._provider_chain("reasoning", desk_code="bank_credit_nim", high_priority=True)[0] == (
        "openrouter",
        "deepseek/deepseek-v4-pro-0813",
    )
