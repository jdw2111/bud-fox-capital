"""Unit tests for Crypto desk routing, Hyperliquid perp parsing, and Deribit vol aggregation."""

from bfc.agents.planner import DeskSpec, select_eligible_desks
from bfc.ingest.crypto_free import parse_hyperliquid_perps, summarize_deribit_options


def test_select_eligible_desks_routes_crypto_and_excludes_equity_only_desks() -> None:
    desks = [
        DeskSpec("technicals", "price_flow", None, "fast", False, True, None),
        DeskSpec("bear_critic", "risk_critic", None, "reasoning", True, True, None),
        DeskSpec("fundamentals", "fundamental_credit", None, "reasoning", False, True, ["Crypto"]),
        DeskSpec("clinical_catalysts", "domain_conditional", ["Healthcare", "Biotechnology"], "reasoning", False, True, None),
        DeskSpec("crypto_perps_funding", "domain_conditional", ["Crypto"], "fast", False, True, None),
        DeskSpec("crypto_onchain_defi", "domain_conditional", ["Crypto"], "reasoning", False, True, None),
    ]

    crypto_codes = {d.code for d in select_eligible_desks(desks, "Crypto")}
    assert crypto_codes == {"technicals", "bear_critic", "crypto_perps_funding", "crypto_onchain_defi"}

    tech_codes = {d.code for d in select_eligible_desks(desks, "Information Technology")}
    assert tech_codes == {"technicals", "bear_critic", "fundamentals"}

    bio_codes = {d.code for d in select_eligible_desks(desks, "Biotechnology")}
    assert bio_codes == {"technicals", "bear_critic", "fundamentals", "clinical_catalysts"}


def test_parse_hyperliquid_perps() -> None:
    raw = [
        {"universe": [{"name": "BTC"}, {"name": "SOL"}]},
        [
            {"funding": "0.0000125", "markPx": "100000", "oraclePx": "99950", "openInterest": "5000", "dayNtlVlm": "2000000000"},
            {"funding": "-0.00002", "markPx": "200", "oraclePx": "200", "openInterest": "100000", "dayNtlVlm": "50000000"},
        ],
    ]
    parsed = parse_hyperliquid_perps(raw)
    assert "BTC" in parsed and "SOL" in parsed
    assert parsed["BTC"]["open_interest_usd"] == 500_000_000.0
    assert parsed["BTC"]["funding_ann_pct"] > 0
    assert parsed["BTC"]["basis_bps"] == 5.0
    assert parsed["SOL"]["funding_ann_pct"] < 0


def test_summarize_deribit_options() -> None:
    rows = [
        {"instrument_name": "BTC-26DEC26-100000-C", "open_interest": 1200, "mark_iv": 55.0, "underlying_price": 98000},
        {"instrument_name": "BTC-26DEC26-95000-P", "open_interest": 900, "mark_iv": 61.0, "underlying_price": 98000},
        {"instrument_name": "BTC-26DEC26-150000-C", "open_interest": 300, "mark_iv": 70.0, "underlying_price": 98000},
    ]
    res = summarize_deribit_options(rows)
    assert res["call_oi"] == 1500.0
    assert res["put_oi"] == 900.0
    assert res["put_call_oi_ratio"] == 0.6
    assert res["avg_atm_call_iv_pct"] == 55.0
    assert res["avg_atm_put_iv_pct"] == 61.0
    assert res["iv_skew_put_minus_call_pts"] == 6.0
