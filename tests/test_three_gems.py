"""Unit tests for the 3 Decepticon-inspired reliability upgrades:
  1. Baseline-Diff Re-Assessment (`compute_thesis_delta`)
  2. Price-Preflight Budget Gate (`LLMRouter.preflight_pricing_check`)
  3. Lightweight Transitive Fact Revocation (`classify_material_revocation_filing`)
"""

from __future__ import annotations

import pytest

from bfc.config import Settings
from bfc.llm.router import LLMRouter, PricingPreflightError
from bfc.ops.thesis_drift import (
    classify_material_revocation_filing,
    compute_thesis_delta,
)


def _live_like_catalog() -> dict[str, tuple[float, float]]:
    return {
        "google/gemini-4-carbon": (4.0, 20.0),
        "google/gemini-helium": (1.5, 7.5),
        "google/gemini-3.5-flash-lite": (0.30, 2.50),
        "deepseek/deepseek-v4-pro-0813": (1.32, 3.96),
        "deepseek/deepseek-v4.1-flash-1214": (0.034, 0.46),
        "qwen/qwen4-35b-a3b": (0.02, 0.15),
    }


def test_price_preflight_passes_current_3lab_stack() -> None:
    s = Settings(openrouter_api_key="or-test-key")
    r = LLMRouter(s)
    receipt = r.preflight_pricing_check(
        include_high_priority=True,
        catalog=_live_like_catalog(),
        enforce=True,
    )
    assert receipt["passed"] is True
    assert receipt["violations"] == []
    assert receipt["checked_count"] >= 6


def test_price_preflight_blocks_tail_price_spike() -> None:
    s = Settings(openrouter_api_key="or-test-key")
    r = LLMRouter(s)
    spiked = _live_like_catalog()
    # Simulate tail Google model drifting to $1.50/$7.50 (exceeds standard $0.60/$3.00 ceiling)
    spiked["google/gemini-3.5-flash-lite"] = (1.50, 7.50)
    with pytest.raises(PricingPreflightError, match="exceeds standard ceiling"):
        r.preflight_pricing_check(desk_codes=["bear_critic"], include_high_priority=False, catalog=spiked, enforce=True)


def test_price_preflight_blocks_missing_or_zero_pricing() -> None:
    s = Settings(openrouter_api_key="or-test-key")
    r = LLMRouter(s)

    missing_cat = _live_like_catalog()
    del missing_cat["qwen/qwen4-35b-a3b"]
    with pytest.raises(PricingPreflightError, match="Missing or wildcard"):
        r.preflight_pricing_check(desk_codes=["technicals"], catalog=missing_cat, enforce=True)

    zero_cat = _live_like_catalog()
    zero_cat["deepseek/deepseek-v4.1-flash-1214"] = (0.0, 0.0)
    with pytest.raises(PricingPreflightError, match="Zero/unpriced"):
        r.preflight_pricing_check(desk_codes=["fundamentals"], catalog=zero_cat, enforce=True)


def test_baseline_diff_detects_regression_and_bear_flip() -> None:
    base = {
        "consensus_score": 0.64,
        "desks_reporting": 6,
        "bear_critic_stance": 0,
        "desk_stances": {
            "fundamentals": 1,
            "technicals": 1,
            "options_vol": 1,
            "sentiment_news": 1,
            "short_interest": 1,
            "bear_critic": 0,
        },
        "risk_flags": [],
        "coverage_complete": True,
    }
    cur = {
        "consensus_score": 0.41,
        "desks_reporting": 6,
        "bear_critic_stance": -1,
        "desk_stances": {
            "fundamentals": 1,
            "technicals": -1,
            "options_vol": 1,
            "sentiment_news": 1,
            "short_interest": 1,
            "bear_critic": -1,
        },
        "risk_flags": ["bear_critic_opposed", "sec_dilution_flag"],
        "coverage_complete": True,
    }
    delta = compute_thesis_delta(base, cur, position_direction="bullish")
    assert delta["status"] == "REGRESSED"
    assert delta["consensus_delta"] == -0.23
    kinds = {c["kind"] for c in delta["changes"]}
    assert "REGRESSED" in kinds
    assert "NEW" in kinds
    assert delta["counts"]["new"] == 2


def test_baseline_diff_never_marks_missing_coverage_as_resolved() -> None:
    """Strict comparison correctness: absent desk/partial run CANNOT close a prior risk flag."""
    base = {
        "consensus_score": 0.55,
        "desks_reporting": 6,
        "bear_critic_stance": -1,
        "desk_stances": {
            "fundamentals": 1,
            "technicals": 1,
            "options_vol": 1,
            "sentiment_news": 1,
            "short_interest": 1,
            "bear_critic": -1,
        },
        "risk_flags": ["sec_dilution_flag"],
        "coverage_complete": True,
    }
    # Partial run missing fundamentals & bear_critic
    partial_cur = {
        "consensus_score": 0.58,
        "desks_reporting": 4,
        "bear_critic_stance": None,
        "desk_stances": {
            "technicals": 1,
            "options_vol": 1,
            "sentiment_news": 1,
            "short_interest": 1,
        },
        "risk_flags": [],
        "coverage_complete": False,
    }
    delta = compute_thesis_delta(base, partial_cur, position_direction="bullish")
    assert delta["status"] == "INCOMPLETE"
    assert delta["counts"]["resolved"] == 0
    assert delta["counts"]["incomplete"] >= 2
    assert set(delta["missing_desks"]) == {"bear_critic", "fundamentals"}

    # Same risk clearing on a FULL comparable sweep DOES mark RESOLVED
    full_cur = {
        **base,
        "consensus_score": 0.72,
        "risk_flags": [],
        "coverage_complete": True,
    }
    delta_ok = compute_thesis_delta(base, full_cur, position_direction="bullish")
    assert delta_ok["status"] == "IMPROVED"
    assert delta_ok["counts"]["resolved"] == 1


def test_baseline_diff_premise_revoked_takes_precedence() -> None:
    cur = {
        "consensus_score": 0.65,
        "desks_reporting": 6,
        "bear_critic_stance": 0,
        "desk_stances": {"fundamentals": 1, "technicals": 1, "options_vol": 1, "bear_critic": 0},
        "risk_flags": [],
        "coverage_complete": True,
    }
    delta = compute_thesis_delta(
        cur,
        cur,
        position_direction="bullish",
        active_revocation={"form_type": "S-3", "reason": "New $500M dilution shelf filed"},
    )
    assert delta["status"] == "PREMISE_REVOKED"
    assert delta["counts"]["revoked"] == 1


def test_transitive_revocation_filing_classifier() -> None:
    ok_s3, sev_s3, desks_s3 = classify_material_revocation_filing(form_type="S-3")
    assert ok_s3 is True and sev_s3 == "critical"
    assert "biotech_runway_dilution" in desks_s3 and "bear_critic" in desks_s3
    assert "technicals" not in desks_s3

    ok_10q, sev_10q, desks_10q = classify_material_revocation_filing(form_type="10-Q")
    assert ok_10q is True and sev_10q == "material"
    assert "fundamentals" in desks_10q and "options_vol" not in desks_10q

    ok_rest, sev_rest, _ = classify_material_revocation_filing(form_type="8-K", items=["4.02"])
    assert ok_rest is True and sev_rest == "critical"

    ok_earn, sev_earn, _ = classify_material_revocation_filing(form_type="8-K", event_category="earnings", items=["2.02"])
    assert ok_earn is True and sev_earn == "material"

    # Routine non-material 8-K exhibit should NOT trigger revocation spam
    ok_noise, _, _ = classify_material_revocation_filing(form_type="8-K", event_category="general_corporate", severity_flag="normal", items=["8.01", "9.01"])
    assert ok_noise is False
