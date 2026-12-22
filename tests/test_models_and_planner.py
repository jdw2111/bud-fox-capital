"""Unit tests for models, conditional biotech desk selection, Tier-1 caps & Trade Structurer."""

import pytest

from bfc.agents.consensus import MarketContext, select_trade_structure
from bfc.agents.planner import DeskSpec, select_eligible_desks
from bfc.models import DeskVerdict, HypothesisPayload
from bfc.screener.tier1 import TriggerCandidate, apply_daily_trigger_caps


def test_conditional_biotech_desks_only_fire_on_healthcare_biotech():
    desks = [
        DeskSpec("technicals", "price_flow", None, "fast", False, True),
        DeskSpec("bear_critic", "risk_critic", None, "reasoning", True, True),
        DeskSpec("clinical_catalysts", "domain_conditional", ["Healthcare", "Biotechnology"], "reasoning", False, True),
        DeskSpec("biotech_runway_dilution", "domain_conditional", ["Healthcare", "Biotechnology"], "fast", False, True),
        DeskSpec("trade_structurer", "structuring", None, "reasoning", False, True),
    ]
    tech_codes = {d.code for d in select_eligible_desks(desks, "Technology")}
    bio_codes = {d.code for d in select_eligible_desks(desks, "Biotechnology")}

    assert tech_codes == {"technicals", "bear_critic"}
    assert bio_codes == {"technicals", "bear_critic", "clinical_catalysts", "biotech_runway_dilution"}


def test_hypothesis_transition_enforces_close_and_reopen_reasons():
    h_open = HypothesisPayload(status="open", thesis="NVDA call spread on AI demand")
    with pytest.raises(ValueError, match="close_reason"):
        HypothesisPayload(status="closed", thesis=h_open.thesis).validate_transition(h_open)

    h_closed = HypothesisPayload(status="closed", thesis=h_open.thesis, close_reason="IV too rich")
    h_closed.validate_transition(h_open)

    with pytest.raises(ValueError, match="new_evidence"):
        HypothesisPayload(status="reopened", thesis=h_open.thesis).validate_transition(h_closed)

    h_reopened = HypothesisPayload(
        status="reopened",
        thesis=h_open.thesis,
        new_evidence="IV rank dropped from 82 to 38 post-earnings",
        reopen_reason="Vega drag resolved",
    )
    h_reopened.validate_transition(h_closed)


def test_trade_structurer_respects_equity_only_vs_call_spread_vs_collar():
    bull_ctx = MarketContext(
        ticker="NVDA",
        direction="bullish",
        consensus_score=0.81,
        desks_aligned="13/15 bullish",
        avg_iv=0.55,
        option_oi=15000,
        option_spread_pct=0.03,
        has_upcoming_binary=False,
    )
    # Options strategist gets a vertical call spread
    p_opts = select_trade_structure(bull_ctx, allowed_instruments=["equity", "call_spread", "put_spread"])
    assert p_opts.structure_kind == "call_spread"

    # Equity-only user NEVER gets options
    p_eq = select_trade_structure(bull_ctx, allowed_instruments=["equity"])
    assert p_eq.structure_kind == "equity_long"

    # Illiquid chain downgrades to equity cleanly
    illiquid_ctx = MarketContext(
        ticker="SMID",
        direction="bullish",
        consensus_score=0.78,
        desks_aligned="11/13 bullish",
        avg_iv=0.90,
        option_oi=120,
        option_spread_pct=0.25,
        has_upcoming_binary=True,
    )
    p_ill = select_trade_structure(illiquid_ctx, allowed_instruments=["equity", "call_spread", "collar"])
    assert p_ill.structure_kind == "equity_long"

    # Biotech user with liquid binary catalyst gets a collar
    bio_ctx = MarketContext(
        ticker="VRTX",
        direction="bullish",
        consensus_score=0.79,
        desks_aligned="12/15 bullish",
        avg_iv=0.62,
        option_oi=8000,
        option_spread_pct=0.04,
        has_upcoming_binary=True,
    )
    p_bio = select_trade_structure(bio_ctx, allowed_instruments=["equity", "collar"])
    assert p_bio.structure_kind == "collar"


def test_tier1_daily_trigger_caps_separate_core_and_biotech():
    cands = [
        TriggerCandidate(1, "NVDA", "Technology", "core", 9.0, ["vol"]),
        TriggerCandidate(2, "AAPL", "Technology", "core", 8.0, ["vol"]),
        TriggerCandidate(3, "MSFT", "Technology", "core", 7.0, ["vol"]),
        TriggerCandidate(4, "VKTX", "Biotechnology", "biotech", 8.5, ["fda"]),
        TriggerCandidate(5, "PCVX", "Biotechnology", "biotech", 6.5, ["fda"]),
    ]
    picked = apply_daily_trigger_caps(cands, max_core=2, max_biotech=1)
    assert [c.ticker for c in picked] == ["NVDA", "VKTX", "AAPL"]


def test_desk_verdict_normalizes_ticker_and_bounds():
    v = DeskVerdict(
        ticker="  nvda ",
        desk_code="options_vol",
        stance=2,
        confidence=0.85,
        invalidation_rule="Close below 20D SMA",
        summary="Strong call skew expansion with rising OI across 45D expiries.",
    )
    assert v.ticker == "NVDA"


def test_openrouter_chain_and_think_tag_json_extraction():
    from bfc.config import Settings
    from bfc.llm.router import LLMRouter, extract_json_object

    s = Settings(OPENROUTER_API_KEY="sk-or-test-key")
    router = LLMRouter(s)
    assert router._provider_chain("fast")[0] == ("openrouter", "deepseek/deepseek-v4.1-flash-1214")
    assert router._provider_chain("reasoning")[0] == ("openrouter", "google/gemini-4-carbon")

    raw = '<think>Analyzing IV skew and OI walls...</think>\n```json\n{"ticker":"NVDA","stance":2}\n```'
    assert extract_json_object(raw) == {"ticker": "NVDA", "stance": 2}
