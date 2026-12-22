from datetime import date, timedelta

from bfc.agents.tools import get_allowed_evidence_domains
from bfc.ops.macro_strategist import (
    build_deterministic_macro_brief,
    classify_macro_calendar_event,
    compute_macro_telemetry_from_series,
    format_macro_context_for_stock,
)


def test_macro_telemetry_and_sector_tilts_high_rates_strong_dollar():
    d0 = date(2026, 6, 1)
    dgs10 = [(d0 + timedelta(days=i), 4.40 + 0.008 * i) for i in range(70)]
    dfii10 = [(d0 + timedelta(days=i), 2.10 + 0.004 * i) for i in range(70)]
    t10yie = [(d0 + timedelta(days=i), 2.30) for i in range(70)]
    usd = [(d0 + timedelta(days=i), 120.0 + 0.08 * i) for i in range(70)]
    # 13 monthly CPI points (~3.2% YoY, ~3.8% 3M ann)
    cpi = [(date(2025, 11, 1) + timedelta(days=30 * i), 300.0 * (1.0026 ** i)) for i in range(13)]
    cpi[-1] = (cpi[-1][0], cpi[-4][1] * 1.010)
    # 12 monthly UNRATE points (Sahm delta = 0.20 -> resilient)
    unrate = [(date(2026, 1, 1) + timedelta(days=30 * i), 4.0 + (0.2 if i >= 9 else 0.0)) for i in range(12)]
    # 18 weekly jobless claims (~220K)
    icsa = [(date(2026, 8, 1) + timedelta(days=7 * i), 220000.0) for i in range(18)]

    tel = compute_macro_telemetry_from_series(
        {
            "DGS10": dgs10,
            "DFII10": dfii10,
            "T10YIE": t10yie,
            "T10Y2Y": [(d0 + timedelta(days=69), 0.25)],
            "DTWEXBGS": usd,
            "CPIAUCSL": cpi,
            "UNRATE": unrate,
            "ICSA": icsa,
            "BAMLH0A0HYM2": [(d0 + timedelta(days=69), 3.65)],
            "VIXCLS": [(d0 + timedelta(days=69), 18.5)],
            "NFCI": [(d0 + timedelta(days=69), -0.40)],
        }
    )
    assert tel["rates"]["dgs10_pct"] > 4.90
    assert tel["rates"]["real_10y_tips_pct"] > 2.30
    assert tel["dollar"]["regime"] == "strengthening"
    assert tel["econ_reports"]["cpi_yoy_pct"] is not None and tel["econ_reports"]["cpi_yoy_pct"] > 2.5
    assert tel["econ_reports"]["sahm_rule_delta"] == 0.2
    assert tel["econ_reports"]["icsa_4w_avg"] == 220000

    brief = build_deterministic_macro_brief(tel)
    assert brief["sector_tilts"]["Real Estate"]["tilt"] == "headwind"
    assert brief["sector_tilts"]["Financials"]["tilt"] == "tailwind"
    assert brief["sector_tilts"]["Materials"]["tilt"] == "headwind"

    ctx = format_macro_context_for_stock(brief, sector="Real Estate", us_pct=40.0, refi_risk_score=62.0)
    assert ctx["sector_tilt"]["tilt"] == "headwind"
    assert len(ctx["stock_macro_flags"]) == 2


def test_macro_calendar_event_filter_keeps_only_tier1_us_releases():
    keep, is_bin, tag = classify_macro_calendar_event("Fed Interest Rate Decision", "High")
    assert keep is True and is_bin is True and tag == "FOMC Rate Decision"

    keep, is_bin, tag = classify_macro_calendar_event("Core Inflation Rate YoY (Dec)", "High")
    assert keep is True and is_bin is True and "CPI" in tag

    keep, is_bin, tag = classify_macro_calendar_event("Non Farm Payrolls (Dec)", "High")
    assert keep is True and is_bin is True and tag == "Nonfarm Payrolls"

    keep, is_bin, tag = classify_macro_calendar_event("Initial Jobless Claims (Jan/16)", "High")
    assert keep is True and is_bin is False

    # Filter out noisy duplicates / non-tier1 prints
    assert classify_macro_calendar_event("Jobless Claims 4-Week Average (Jan/16)", "High")[0] is False
    assert classify_macro_calendar_event("Continuing Jobless Claims (Jan/09)", "High")[0] is False
    assert classify_macro_calendar_event("API Crude Oil Stock Change", "Medium")[0] is False


def test_macro_overlay_respects_information_walls():
    assert "macro_regime" in get_allowed_evidence_domains("bear_critic")
    assert "macro_regime" in get_allowed_evidence_domains("technicals")
    assert "macro_regime" not in get_allowed_evidence_domains("fundamentals")
    assert "macro_regime" not in get_allowed_evidence_domains("options_vol")
