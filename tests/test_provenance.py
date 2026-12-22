"""Unit tests for anti-hallucination fact provenance & untrusted-data framing."""

from bfc.provenance import verify_fact_provenance, wrap_untrusted_data


def test_wrap_untrusted_data_contains_matching_nonce():
    wrapped, nonce = wrap_untrusted_data("NVDA_options", '{"iv": 0.52}')
    assert f"<<<UNTRUSTED_DATA:NVDA_options:{nonce}>>>" in wrapped
    assert f"<<<END_UNTRUSTED_DATA:NVDA_options:{nonce}>>>" in wrapped
    assert '{"iv": 0.52}' in wrapped


def test_provenance_passes_on_verbatim_tool_output():
    tool_outputs = [
        'SNAPSHOT[edgar:filing_excerpt]: {"cash_usd": 420000000, "runway_months": 19.5, "ticker": "VKTX"}',
        'OPTIONS_CHAIN_SUMMARY:\n{"expiry_date": "2027-01-15", "total_oi": 18420, "avg_iv": 0.612}',
    ]
    res = verify_fact_provenance(
        ['"runway_months": 19.5', '"total_oi": 18420'],
        tool_outputs,
    )
    assert res.verified is True
    assert res.matched_quotes == 2


def test_provenance_rejects_fabricated_numbers():
    tool_outputs = ['SNAPSHOT[edgar]: {"cash_usd": 120000000, "runway_months": 8.2}']
    res = verify_fact_provenance(['"runway_months": 24.0'], tool_outputs)
    assert res.verified is False
    assert "unmatched_quote" in res.reason


def test_provenance_rejects_self_echoed_agent_input():
    tool_outputs = ['ECHO_RESULT: Bullish breakout confirmed with 10x volume']
    prior_inputs = ['echo "Bullish breakout confirmed with 10x volume"']
    res = verify_fact_provenance(
        ['Bullish breakout confirmed with 10x volume'],
        tool_outputs,
        prior_agent_inputs=prior_inputs,
    )
    assert res.verified is False
    assert "echoed_from_agent_input" in res.reason


def test_short_quotes_require_full_line_match():
    tool_outputs = ["metric: 42.5\nPASS\nend"]
    assert verify_fact_provenance(["PASS"], tool_outputs).verified is True
    # "42" is < 12 chars and only a substring, not a full line
    assert verify_fact_provenance(["42"], tool_outputs).verified is False


def test_provenance_handles_subset_json_object_with_boolean_field():
    tool_outputs = [
        'TRANSCRIPT: {"fiscal_year": 2027, "fiscal_quarter": 3, "guidance_raised_flag": false, "opening_excerpt": "long text"}'
    ]
    quote = '{"fiscal_year": 2027, "fiscal_quarter": 3, "guidance_raised_flag": false}'
    assert verify_fact_provenance([quote], tool_outputs).verified is True
    # Fabricating any single pair must still fail
    bad_quote = '{"fiscal_year": 2027, "fiscal_quarter": 3, "guidance_raised_flag": true}'
    assert verify_fact_provenance([bad_quote], tool_outputs).verified is False


def test_provenance_handles_unicode_em_dash_escape():
    tool_outputs = ['NOTE: "HY spreads wide \\u2014 refi risk rising"']
    assert verify_fact_provenance(['HY spreads wide — refi risk rising'], tool_outputs).verified is True


def test_provenance_handles_unquoted_json_key_and_cross_section_pairs():
    tool_outputs = [
        'PROFILE: {"adv_usd_20d": 46405264691}',
        'SHORT: {"short_pct_of_float": 0.014400001, "short_ratio_days_to_cover": 0.95}',
    ]
    assert verify_fact_provenance(
        [
            'short_pct_of_float: 0.014400001',
            '"adv_usd_20d": 46405264691, "short_ratio_days_to_cover": 0.95',
        ],
        tool_outputs,
    ).verified is True
    assert verify_fact_provenance(['short_pct_of_float: 0.999'], tool_outputs).verified is False


def test_provenance_handles_symmetric_unicode_typography_and_control_char_emdash():
    tool_outputs = [
        'NEWS: {"title": "AbbVie\\u2019s Skyrizi Is Dosed Quarterly. Oruka\\u2019s Once-a-Year Data Is \\u201cA New Treatment Paradigm\\u201d"}',
        'NEWS2: {"title": "ORKA Stock Hits 6.5-Year Highs \\u2013 Oruka\\u2019s Psoriasis Trial Data Exceeds Clear Street\\u2019s \\u2018Bull-Case Threshold\\u2019"}',
        'EVENT: {"event_type": "earnings", "title": "STZ Earnings Release (2027-01-06) \\u00b7 EPS Est $2.74 \\u00b7 Rev Est $2.18B", "is_binary": true}',
        'REFI: {"cash_to_debt_ratio": 0.783, "cash_usd": 249643000000.0, "credit_spread_note": "Manageable leverage & liquidity \\u2014 moderate sensitivity to credit spread widening; monitor maturity cadence rather than assuming acute refi distress."}',
    ]
    quotes = [
        "AbbVie’s Skyrizi Is Dosed Quarterly. Oruka’s Once-a-Year Data Is “A New Treatment Paradigm”",
        "ORKA Stock Hits 6.5-Year Highs – Oruka’s Psoriasis Trial Data Exceeds Clear Street’s ‘Bull-Case Threshold’",
        '{"event_type": "earnings", "title": "STZ Earnings Release (2027-01-06) · EPS Est $2.74 · Rev Est $2.18B", "is_binary": true}',
        '"cash_to_debt_ratio": 0.783, "cash_usd": 249643000000.0, "credit_spread_note": "Manageable leverage & liquidity \x14 moderate sensitivity to credit spread widening; monitor maturity cadence rather than assuming acute refi distress."',
    ]
    res = verify_fact_provenance(quotes, tool_outputs)
    assert res.verified is True, res.reason
    assert res.matched_quotes == 4


def test_provenance_handles_multi_field_unquoted_kv_and_leading_entity():
    tool_outputs = [
        'ELITE_13F:\n{"fund_name": "BVF Inc.", "fund_style": "biotech_specialist", "report_date": "2026-09-30", "value_usd": 135802003, "shares": 9163428, "position_action": "INCREASED"}',
        'UOA:\n{"contract": "ORKA270115C00120000", "est_premium_usd": 4914000.0, "expiry": "2027-01-15", "iv": 0.609, "oi": 31, "right": "CALL", "strike": 120.0, "vol_oi_ratio": 167.74, "volume": 5200}',
        'EARN:\n{"eps_surprise_pct": 21.563, "rev_surprise_pct": 11.593, "beat_streak": 6}',
        'FIN:\n{"cash_usd": "249643000000.00", "runway_months": 53.3, "ticker": "IOVA", "total_debt_usd": null}',
    ]
    quotes = [
        "BVF Inc., fund_style: biotech_specialist, report_date: 2026-09-30, value_usd: 135802003, shares: 9163428, position_action: INCREASED",
        "est_premium_usd: 4914000.0, expiry: 2027-01-15, iv: 0.609, oi: 31, right: CALL, strike: 120.0, vol_oi_ratio: 167.74, volume: 5200",
        "eps_surprise_pct: 21.563, rev_surprise_pct: 11.593, beat_streak: 6",
        "runway_months: 53.3, ticker: IOVA, total_debt_usd: null",
        '"cash_usd": 249643000000.0',
    ]
    assert verify_fact_provenance(quotes, tool_outputs).verified is True
    # Hallucinating ANY single field in an unquoted KV list MUST fail
    assert verify_fact_provenance(
        ["BVF Inc., fund_style: biotech_specialist, value_usd: 999999999"], tool_outputs
    ).verified is False
    assert verify_fact_provenance(
        ["Fake Fund LLC, fund_style: biotech_specialist, value_usd: 135802003"], tool_outputs
    ).verified is False
    assert verify_fact_provenance(['"cash_usd": 249643000001.0'], tool_outputs).verified is False


def test_provenance_handles_nested_json_subsets_and_blocks_cross_key_contamination():
    tool_outputs = [
        'SNAPSHOT[fred:macro_credit]: {"DGS10": {"delta_1obs": 0.05, "label": "10Y Treasury", "latest": {"date": "2026-12-14", "value": 4.86}, "percentile_5y": 95.3}, "VIXCLS": {"delta_1obs": 1.36, "label": "CBOE VIX", "latest": {"date": "2026-12-14", "value": 24.61}, "percentile_5y": 85.9}}'
    ]
    good = [
        '"VIXCLS": {"latest": {"value": 24.61}, "percentile_5y": 85.9}',
        '{"DGS10": {"latest": {"value": 4.86}, "percentile_5y": 95.3}}',
    ]
    assert verify_fact_provenance(good, tool_outputs).verified is True
    # Wrong value in nested dict MUST fail
    assert verify_fact_provenance(
        ['"VIXCLS": {"latest": {"value": 24.62}, "percentile_5y": 85.9}'], tool_outputs
    ).verified is False
    # Cross-key contamination (DGS10's value placed under VIXCLS) MUST fail
    assert verify_fact_provenance(
        ['"VIXCLS": {"latest": {"value": 4.86}}'], tool_outputs
    ).verified is False


def test_provenance_handles_structured_boolean_and_outer_wrappers():
    tool_outputs = [
        'TRANSCRIPT: {"fiscal_year": 2026, "guidance_raised_flag": false, "dilution_flag": false, "refi_tier": "manageable", "position_action": "INCREASED", "pct_vs_10d_vwap": -2.39}',
        'FILING: Pursuant to the License Agreement, the Company has agreed to issue 10,303,030 shares of the Company’s common stock at an issuance price of $16.50 per share.',
    ]
    good = [
        '"guidance_raised_flag": false',
        '"dilution_flag": false',
        '"refi_tier": "manageable"',
        'position_action": "INCREASED"',
        '{"pct_vs_10d_vwap": -2.39}',
        "The Company has agreed to issue 10,303,030 shares of the Company’s common stock at an issuance price of $16.50 per share",
    ]
    assert verify_fact_provenance(good, tool_outputs).verified is True
    # Flipping boolean or enum MUST fail
    assert verify_fact_provenance(['"guidance_raised_flag": true'], tool_outputs).verified is False
    assert verify_fact_provenance(['"refi_tier": "distressed"'], tool_outputs).verified is False
    assert verify_fact_provenance(['{"pct_vs_10d_vwap": 2.39}'], tool_outputs).verified is False


def test_provenance_accepts_short_headline_only_as_entire_json_field():
    tool_outputs = ['NEWS: {"headlines": [{"publisher": "Reuters", "title": "Boston Beer names next CEO"}], "sector": "Consumer Staples"}']
    assert verify_fact_provenance(["Boston Beer names next CEO"], tool_outputs).verified is True
    # Partial short fragments of a field must still fail
    assert verify_fact_provenance(["Boston Beer names"], tool_outputs).verified is False
    assert verify_fact_provenance(["Boston Beer fires CEO"], tool_outputs).verified is False
    # Generic short field values like "Consumer Staples" (< 12 chars rule aside) still require whole-field equality
    assert verify_fact_provenance(["Staples sector"], tool_outputs).verified is False


def test_provenance_handles_ellipsis_only_when_every_segment_is_substantive_and_exact():
    tool_outputs = [
        'ELITE_13F: {"fund_name": "Millennium Management LLC", "fund_style": "quant_pod", "shares": 389728, "position_action": "INCREASED"}'
    ]
    assert verify_fact_provenance(
        ['"fund_name": "Millennium Management LLC" ... "position_action": "INCREASED"'],
        tool_outputs,
    ).verified is True
    assert verify_fact_provenance(
        ["Millennium Management LLC... position_action: INCREASED"],
        tool_outputs,
    ).verified is True
    assert verify_fact_provenance(
        ['"fund_name": "Millennium Management LLC" ... "position_action": "SOLD"'],
        tool_outputs,
    ).verified is False
    assert verify_fact_provenance(
        ["Fake Capital Partners LLC... position_action: INCREASED"],
        tool_outputs,
    ).verified is False


def test_provenance_handles_empty_kv_js_objects_case_insensitive_keys_and_truncated_arrays():
    tool_outputs = [
        'ELITE_13F: {"fund_name": "Baker Bros. Advisors LP", "fund_style": "biotech_specialist", "report_date": "2026-09-30", "value_usd": 2072417207, "shares": 21860941, "put_call": "", "pct_of_fund": "9.848", "qoq_shares_pct": "9.75", "position_action": "INCREASED"}',
        'INSIDER: {"transaction_date": "2026-11-16", "insider_name": "SANDS ROBERT", "insider_title": "", "tx_code": "S", "shares": "150000.0000", "price_usd": "145.0000", "dollar_value_usd": "21750000.00", "is_10b5_1": false}',
        'EARN: {"eps_actual": 3.03, "eps_estimate": 2.93, "eps_surprise_pct": 3.413, "beat_streak": 11}',
        'FMP: {"price_target": {"consensus": 210.6, "high": 236, "low": 195, "median": 205.0, "upside_pct": 27.05}}',
        # Truncated outer JSON string (no closing `]` or `}`) like [:1600]-sliced OPTIONS_SURFACE_IV_UOA
        'OPTIONS_SURFACE_IV_UOA: {"trade_date": "2026-12-16", "unusual_contracts_json": [{"contract": "ORKA270115C00120000", "est_premium_usd": 4914000.0, "expiry": "2027-01-15", "iv": 0.609, "oi": 31, "right": "CALL", "strike": 120.0, "vol_oi_ratio": 167.74, "volume": 5200}, {"contract": "TRUNCATED',
    ]
    good = [
        "Baker Bros. Advisors LP, fund_style: biotech_specialist, report_date: 2026-09-30, value_usd: 2072417207, shares: 21860941, put_call: , pct_of_fund: 9.848, qoq_shares_pct: 9.75, position_action: INCREASED",
        "transaction_date: 2026-11-16, insider_name: SANDS ROBERT, insider_title: , tx_code: S, shares: 150000.0000, price_usd: 145.0000, dollar_value_usd: 21750000.00, is_10b5_1: false",
        "EPS_actual: 3.03, EPS_estimate: 2.93, EPS_surprise_pct: 3.413, beat_streak: 11",
        "price_target: {consensus: 210.6, high: 236, low: 195, median: 205.0, upside_pct: 27.05}",
        'unusual_contracts_json: [{"contract": "ORKA270115C00120000", "est_premium_usd": 4914000.0, "expiry": "2027-01-15", "iv": 0.609, "oi": 31, "right": "CALL", "strike": 120.0, "vol_oi_ratio": 167.74, "volume": 5200}]',
    ]
    res = verify_fact_provenance(good, tool_outputs)
    assert res.verified is True, res.reason
    # Fabricated values inside JS object or truncated array MUST fail
    assert verify_fact_provenance(
        ["price_target: {consensus: 250.0, high: 236}"], tool_outputs
    ).verified is False
    assert verify_fact_provenance(
        ['unusual_contracts_json: [{"contract": "ORKA270115C00120000", "est_premium_usd": 9999999.0}]'],
        tool_outputs,
    ).verified is False
