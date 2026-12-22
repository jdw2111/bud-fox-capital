"""Unit tests for Universe Coverage Matrix and Real-Time SEC EDGAR Live Poller."""

from __future__ import annotations

from bfc.ingest.sec_live_poller import (
    _pick_primary_doc_from_index,
    map_filing_to_alert,
    map_filing_to_corporate_event_type,
    normalize_cik_10,
    strip_html_to_text,
)
from bfc.ops.coverage_audit import (
    classify_coverage_freshness,
    expected_desks_for_company,
)


def test_coverage_freshness_and_expected_desks() -> None:
    assert classify_coverage_freshness(desks_reviewed=0, age_hours=None) == "never"
    assert classify_coverage_freshness(desks_reviewed=7, age_hours=12.0) == "fresh"
    assert classify_coverage_freshness(desks_reviewed=7, age_hours=24.0 * 9) == "aging"
    assert classify_coverage_freshness(desks_reviewed=7, age_hours=24.0 * 18) == "stale"

    desks = [
        {"code": "technicals", "sector_filter": None},
        {"code": "fundamentals", "sector_filter": None},
        {"code": "bear_critic", "sector_filter": None},
        {"code": "clinical_catalysts", "sector_filter": ["Healthcare"]},
        {"code": "crypto_perps_funding", "sector_filter": ["Crypto"]},
    ]
    assert expected_desks_for_company(sector="Technology", enabled_desks=desks) == [
        "technicals",
        "fundamentals",
        "bear_critic",
    ]
    assert "clinical_catalysts" in expected_desks_for_company(sector="Healthcare", enabled_desks=desks)
    crypto_exp = expected_desks_for_company(sector="Crypto", enabled_desks=desks)
    assert "crypto_perps_funding" in crypto_exp
    assert "fundamentals" not in crypto_exp


def test_sec_live_poller_helpers() -> None:
    assert normalize_cik_10("320193") == "0000320193"
    assert normalize_cik_10("0001045810") == "0001045810"
    assert normalize_cik_10("") is None

    txt = strip_html_to_text("<html><style>.x{color:red}</style><body><h1>Item 5.02</h1><p>CFO&nbsp;resigned.</p></body></html>")
    assert "Item 5.02" in txt and "CFO resigned." in txt and "color:red" not in txt

    assert map_filing_to_corporate_event_type("S-3", "") == ("s3_shelf", False)
    assert map_filing_to_corporate_event_type("8-K", "fda_clinical") == ("clinical_readout", True)
    assert map_filing_to_corporate_event_type("10-Q", "") == ("earnings", False)

    al = map_filing_to_alert(
        ticker="NVDA",
        form_type="8-K",
        event_category="exec_turnover",
        severity_flag="critical",
        headline="C-Suite Departure Disclosed (Item 5.02)",
        items=["5.02"],
    )
    assert al is not None and al[1] == "critical" and "NVDA" in al[2]

    idx = {
        "directory": {
            "item": [
                {"name": "ex99-1.htm", "size": 25000},
                {"name": "nvda-8k.htm", "size": 12000},
                {"name": "FilingSummary.xml", "size": 4000},
            ]
        }
    }
    assert _pick_primary_doc_from_index(idx, "8-K") == "nvda-8k.htm"
