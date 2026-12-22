"""Regression tests for Dual-Model Audit Hardening (GPT-6.3 Astra & Claude Opus 5.5)."""

import pytest

from bfc.agents.consensus import MarketContext, select_trade_structure, validate_vertical_spread_economics
from bfc.config import Settings
from bfc.ops.alpaca import _vault_passphrase
from bfc.ops.credit_context import compute_company_refi_profile, evaluate_anti_capitulation_guardrail
from bfc.ops.model_portfolios import compute_risk_budget_allocation, evaluate_exit_trigger
from bfc.ops.regime_analogs import summarize_forward_outcomes
from bfc.provenance import verify_fact_provenance
from bfc.screener.tier1 import TriggerCandidate, apply_daily_trigger_caps


def test_missing_financials_return_unknown_not_fortress_net_cash() -> None:
    prof = compute_company_refi_profile(
        cash_usd=None,
        total_debt_usd=None,
        ttm_opinc_usd=None,
        ttm_fcf_usd=None,
    )
    assert prof["refi_tier"] == "unknown"
    assert prof["refi_risk_score"] is None


def test_anti_capitulation_guardrail_has_no_fabricated_winrate_claim() -> None:
    g = evaluate_anti_capitulation_guardrail(capitulation_index=82.0, spread_phase="post_peak_healing")
    joined = " ".join(g["reasons"])
    assert ">70%" not in joined
    assert g["triggered"] is True


def test_spread_validator_rejects_missing_spread_and_crossed_quotes() -> None:
    # Missing option_spread_pct must fail liquidity gate (downgrades to equity)
    ctx_missing = MarketContext(
        ticker="NVDA",
        direction="bullish",
        consensus_score=0.75,
        desks_aligned="6/7 bullish",
        avg_iv=0.55,
        option_oi=5000,
        option_spread_pct=None,
        has_upcoming_binary=False,
    )
    prop = select_trade_structure(ctx_missing, allowed_instruments=["equity", "call_spread"])
    assert prop.structure_kind == "equity_long"

    # Crossed/broken quotes rejected (never fabricated as $0.05 debit)
    broken = validate_vertical_spread_economics(
        {"strike": 100.0, "bid": 2.0, "ask": 2.2},
        {"strike": 105.0, "bid": 2.5, "ask": 2.7},
        "call_spread",
    )
    assert broken is None

    # Valid conservative debit: long ask ($4.20) - short bid ($1.80) = $2.40 < width $5.00
    good = validate_vertical_spread_economics(
        {"strike": 100.0, "bid": 4.0, "ask": 4.2},
        {"strike": 105.0, "bid": 1.8, "ask": 2.0},
        "call_spread",
    )
    assert good is not None
    assert good["net_debit"] == 2.40
    assert good["max_profit"] == 2.60


def test_spread_exits_use_spread_value_and_dte_guard() -> None:
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=101.0,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=15,
            max_hold_days=45,
            auto_exit_on_reversal=False,
            current_consensus_score=0.6,
            structure_kind="call_spread",
            spread_ret_pct=-55.0,
            spread_max_ret_pct=150.0,
            min_leg_dte=20,
        )
        == "spread_stop_loss"
    )
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=101.0,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=15,
            max_hold_days=45,
            auto_exit_on_reversal=False,
            current_consensus_score=0.6,
            structure_kind="call_spread",
            spread_ret_pct=10.0,
            spread_max_ret_pct=150.0,
            min_leg_dte=4,
        )
        == "expiry_management_dte5"
    )


def test_risk_budget_sizing_equalizes_equity_and_debit_spread_risk() -> None:
    eq_alloc = compute_risk_budget_allocation(
        nav_usd=100000.0,
        cash_usd=50000.0,
        capital_cap_pct=8.0,
        stop_loss_pct=8.0,
        structure_kind="equity_long",
    )
    opt_alloc = compute_risk_budget_allocation(
        nav_usd=100000.0,
        cash_usd=50000.0,
        capital_cap_pct=8.0,
        stop_loss_pct=8.0,
        structure_kind="call_spread",
    )
    # 8% equity with 8% stop risks $640; debit spread risking $640 gets ~$640 (not $8,000!)
    assert eq_alloc == 8000.0
    assert opt_alloc == 640.0


def test_provenance_blocks_short_boilerplate_substrings() -> None:
    tool_outputs = [
        'HEADER Sector: Technology Industry: Semiconductors revenue_usd=125000000',
        '{"note": "Fortress net-cash \\u2014 strong FCF coverage", "gross_margins": 0.749, "other": 1, "trailing_pe": 13.6}',
    ]
    # Short non-numeric substring of a longer line should be rejected
    res_bad = verify_fact_provenance(["Sector: Technology"], tool_outputs)
    assert res_bad.verified is False
    # Substantive numeric quote passes
    res_ok = verify_fact_provenance(["revenue_usd=125000000"], tool_outputs)
    assert res_ok.verified is True
    # JSON-escaped em-dash (\u2014) matches decoded em-dash (—) verbatim
    res_em = verify_fact_provenance(["Fortress net-cash — strong FCF coverage"], tool_outputs)
    assert res_em.verified is True
    # Non-adjacent JSON key-value pairs pass ONLY when EVERY pair appears verbatim
    res_kv = verify_fact_provenance(['"gross_margins": 0.749, "trailing_pe": 13.6'], tool_outputs)
    assert res_kv.verified is True
    res_kv_fake = verify_fact_provenance(['"gross_margins": 0.749, "trailing_pe": 99.9'], tool_outputs)
    assert res_kv_fake.verified is False


def test_tier1_tie_break_uses_adv_not_alphabetical_ticker() -> None:
    cands = [
        TriggerCandidate(1, "AAA", "Technology", "core", 2.0, ["earnings"], adv_usd_20d=5_000_000),
        TriggerCandidate(2, "ZZZ", "Technology", "core", 2.0, ["earnings"], adv_usd_20d=500_000_000),
    ]
    picked = apply_daily_trigger_caps(cands, max_core=1, max_biotech=0)
    assert [c.ticker for c in picked] == ["ZZZ"]


def test_vault_passphrase_requires_dedicated_bfc_vault_key() -> None:
    with pytest.raises(ValueError, match="BFC_VAULT_KEY"):
        _vault_passphrase(Settings(BFC_SESSION_SECRET="only-session-secret", BFC_VAULT_KEY=""))
    ok = _vault_passphrase(Settings(BFC_VAULT_KEY="dedicated-vault-key-32-chars-min"))
    assert len(ok) == 64


def test_regime_analogs_even_sample_median_is_averaged() -> None:
    eps = [
        {"fwd_20d_pct": 2.0, "fwd_60d_pct": 4.0, "fwd_120d_pct": 6.0, "max_dd_60d_pct": -4.0},
        {"fwd_20d_pct": 6.0, "fwd_60d_pct": 10.0, "fwd_120d_pct": 14.0, "max_dd_60d_pct": -8.0},
    ]
    s = summarize_forward_outcomes(eps)
    assert s["fwd_20d"]["median_pct"] == 4.0
    assert s["median_max_dd_60d_pct"] == -6.0


def test_alpaca_mleg_closing_reverses_sides_and_uses_close_intents() -> None:
    from bfc.ops.alpaca import build_alpaca_mleg_payload

    legs = [
        {"side": "BUY", "right": "CALL", "expiry": "2027-01-22", "strike": 120.0},
        {"side": "SELL", "right": "CALL", "expiry": "2027-01-22", "strike": 130.0},
    ]
    open_p = build_alpaca_mleg_payload(ticker="NVDA", legs=legs, qty=2, limit_price=4.10, closing=False)
    assert open_p["legs"][0]["side"] == "buy"
    assert open_p["legs"][0]["position_intent"] == "buy_to_open"
    assert open_p["legs"][1]["side"] == "sell"
    assert open_p["legs"][1]["position_intent"] == "sell_to_open"

    close_p = build_alpaca_mleg_payload(ticker="NVDA", legs=legs, qty=2, limit_price=None, closing=True)
    assert close_p["type"] == "market"
    assert close_p["legs"][0]["side"] == "sell"
    assert close_p["legs"][0]["position_intent"] == "sell_to_close"
    assert close_p["legs"][1]["side"] == "buy"
    assert close_p["legs"][1]["position_intent"] == "buy_to_close"


def test_fmp_street_intel_and_massive_options_parsers() -> None:
    from datetime import date as _date

    from bfc.ingest.fmp_intel import summarize_fmp_street_intel
    from bfc.ingest.massive_options import parse_massive_option_contract

    intel = summarize_fmp_street_intel(
        ticker="NVDA",
        spot_px=125.0,
        estimates=[
            {"date": "2027-01-31", "revenueAvg": 200e9, "epsAvg": 4.00, "ebitdaAvg": 120e9, "numAnalystsEps": 45},
            {"date": "2028-01-31", "revenueAvg": 250e9, "epsAvg": 5.20, "ebitdaAvg": 150e9, "numAnalystsEps": 40},
        ],
        grades=[
            {"date": "2026-12-01", "gradingCompany": "Goldman Sachs", "action": "upgrade", "previousGrade": "Neutral", "newGrade": "Buy"},
            {"date": "2026-11-20", "gradingCompany": "Morgan Stanley", "action": "upgrade", "previousGrade": "Equal-Weight", "newGrade": "Overweight"},
            {"date": "2026-01-01", "gradingCompany": "Old Firm", "action": "downgrade", "previousGrade": "Buy", "newGrade": "Hold"},
        ],
        grades_consensus={"strongBuy": 20, "buy": 30, "hold": 5, "sell": 0, "strongSell": 0, "consensus": "Strong Buy"},
        pt_consensus={"targetHigh": 200.0, "targetLow": 120.0, "targetConsensus": 160.0, "targetMedian": 162.5},
        pt_summary={"lastMonthCount": 12, "lastMonthAvgPriceTarget": 165.0, "lastQuarterAvgPriceTarget": 150.0, "lastYearAvgPriceTarget": 130.0},
        news=[{"publishedDate": "2026-12-16 14:00", "publisher": "Reuters", "title": "NVDA launches next-gen GPU", "text": "Strong demand..."}],
        as_of=_date(2026, 12, 16),
    )
    assert intel["fwd_rev_growth_pct"] == 25.0
    assert intel["fwd_eps_growth_pct"] == 30.0
    assert intel["price_target"]["upside_pct"] == 30.0
    assert intel["price_target"]["rev_1m_vs_3m_pct"] == 10.0
    assert intel["analyst_grades"]["upgrades_90d"] == 2
    assert intel["analyst_grades"]["downgrades_90d"] == 0  # old Jan 2026 downgrade excluded!

    # Massive Starter payload (Greeks + IV + OI + day.close)
    c = parse_massive_option_contract(
        {
            "details": {"ticker": "O:NVDA270115C00125000", "expiration_date": "2027-01-15", "contract_type": "call", "strike_price": 125},
            "day": {"close": 8.20, "volume": 33979, "vwap": 7.58},
            "greeks": {"delta": 0.534, "gamma": 0.0199, "theta": -0.143, "vega": 0.141},
            "implied_volatility": 0.5699,
            "open_interest": 24374,
        },
        underlying_px=125.0,
    )
    assert c is not None
    assert c["contract_symbol"] == "NVDA270115C00125000"
    assert c["delta"] == 0.534
    assert c["bid"] is not None and c["ask"] is not None and c["ask"] > c["bid"]

    # Illiquid OI<20 contract remains unquoted so liquidity gate rejects it
    ill = parse_massive_option_contract(
        {
            "details": {"ticker": "O:TINY270115C00010000", "expiration_date": "2027-01-15", "contract_type": "call", "strike_price": 10},
            "day": {"close": 0.50, "volume": 0},
            "greeks": {},
            "open_interest": 3,
        },
        underlying_px=10.0,
    )
    assert ill is not None and ill["bid"] is None and ill["ask"] is None


def test_trilab_per_desk_model_routing_diversity() -> None:
    from bfc.llm.router import LLMRouter

    r = LLMRouter(Settings(OPENROUTER_API_KEY="sk-or-test"))
    # Lab 1 (Google Frontier): Gemini 4 Carbon on Top-150 priority, Gemini Helium on tail
    assert r._provider_chain("reasoning", desk_code="bear_critic", high_priority=True)[0] == ("openrouter", "google/gemini-4-carbon")
    assert r._provider_chain("reasoning", desk_code="bear_critic", high_priority=False)[0] == ("openrouter", "google/gemini-3.5-flash-lite")
    # Lab 2 (DeepSeek Open-Weight): V4 Pro on priority, V4.1 Flash on standard
    assert r._provider_chain("fast", desk_code="fundamentals", high_priority=True)[0] == ("openrouter", "deepseek/deepseek-v4-pro-0813")
    assert r._provider_chain("fast", desk_code="fundamentals", high_priority=False)[0] == ("openrouter", "deepseek/deepseek-v4.1-flash-1214")
    assert r._provider_chain("fast", desk_code="earnings_guidance", high_priority=False)[0] == ("openrouter", "deepseek/deepseek-v4.1-flash-1214")
    # Lab 3 (Qwen 4 Apache 2.0 Open-Weight): Technicals, Options Vol, Short Interest, News, Crypto
    assert r._provider_chain("fast", desk_code="options_vol")[0] == ("openrouter", "qwen/qwen4-35b-a3b")
    assert r._provider_chain("fast", desk_code="technicals")[0] == ("openrouter", "qwen/qwen4-35b-a3b")
    # Strict verification: zero OpenAI or Anthropic anywhere in non-desk fallback chains either
    for tier in ("reasoning", "fast"):
        provs = [p for p, _ in r._provider_chain(tier)]
        mods = [m.lower() for _, m in r._provider_chain(tier)]
        assert "openai" not in provs and "anthropic" not in provs
        assert all("gpt" not in m and "claude" not in m for m in mods)
