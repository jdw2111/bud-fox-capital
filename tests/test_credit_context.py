"""Unit tests for Credit Spread Velocity/Path, Refi-Risk Profiling & Anti-Capitulation Engine."""

from bfc.ops.credit_context import (
    classify_spread_phase,
    compute_capitulation_index,
    compute_company_refi_profile,
    evaluate_anti_capitulation_guardrail,
)


def test_classify_spread_phase_distinguishes_500bps_widening_vs_healing():
    # Exact same 500 bps (5.0%) level — three completely different paths!
    p_shock, _ = classify_spread_phase(hy_oas=5.0, chg_20d=1.20, chg_60d=1.40, peak_1y=5.0)
    assert p_shock == "widening_shock"

    p_heal, off = classify_spread_phase(hy_oas=5.0, chg_20d=-0.65, chg_60d=-0.90, peak_1y=6.5)
    assert p_heal == "post_peak_healing"
    assert off == -1.5

    p_grind, _ = classify_spread_phase(hy_oas=4.4, chg_20d=0.15, chg_60d=0.80, peak_1y=4.4)
    assert p_grind == "grinding_wider"

    p_calm, _ = classify_spread_phase(hy_oas=3.2, chg_20d=-0.05, chg_60d=0.10, peak_1y=3.6)
    assert p_calm == "calm"


def test_company_refi_profile_separates_net_cash_fortress_from_levered_burn():
    fortress = compute_company_refi_profile(
        cash_usd=45e9, total_debt_usd=10e9, ttm_opinc_usd=50e9, ttm_fcf_usd=42e9, has_active_shelf_or_atm=False
    )
    assert fortress["refi_tier"] == "fortress_net_cash"
    assert fortress["refi_risk_score"] <= 20.0

    stressed = compute_company_refi_profile(
        cash_usd=120e6, total_debt_usd=900e6, ttm_opinc_usd=-80e6, ttm_fcf_usd=-150e6,
        has_active_shelf_or_atm=True, is_clinical_stage=True,
    )
    assert stressed["refi_tier"] == "acute_funding_stress"
    assert stressed["refi_risk_score"] >= 80.0


def test_capitulation_index_and_short_guardrail():
    calm = compute_capitulation_index(hy_oas=3.1, off_peak_1y=-0.1, vix=14.5, spy_vs_200d_pct=7.0, spread_phase="calm")
    assert calm < 15.0

    bottom = compute_capitulation_index(
        hy_oas=6.2, off_peak_1y=-0.8, vix=36.0, spy_vs_200d_pct=-14.0,
        spread_phase="post_peak_healing", bearish_desk_pct=85.0,
    )
    assert bottom >= 80.0

    g = evaluate_anti_capitulation_guardrail(capitulation_index=bottom, spread_phase="post_peak_healing")
    assert g["triggered"] is True
    assert g["level"] == "extreme_capitulation"
    assert g["extra_short_threshold"] >= 0.10
    assert g["short_size_multiplier"] <= 0.60
