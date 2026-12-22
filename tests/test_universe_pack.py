"""Unit tests for the Real Economy & Mid-Cap Cyclicals 200 universe pack."""

from collections import Counter

from bfc.ingest.universe import REAL_ECONOMY_MIDCAP_200


def test_real_economy_midcap_200_integrity():
    tickers = [e.ticker for e in REAL_ECONOMY_MIDCAP_200]
    assert len(tickers) == 200
    assert len(set(tickers)) == 200, "Duplicate tickers in REAL_ECONOMY_MIDCAP_200"
    assert "CC" in tickers, "Chemours (CC) must be included"
    assert all(e.pack_code == "real_economy_midcap_200" for e in REAL_ECONOMY_MIDCAP_200)
    sectors = Counter(e.sector for e in REAL_ECONOMY_MIDCAP_200)
    assert len(sectors) == 10
    assert sectors["Materials"] >= 30
    assert sectors["Energy"] >= 25
    assert sectors["Industrials"] >= 25
    assert sectors["Financials"] >= 25
