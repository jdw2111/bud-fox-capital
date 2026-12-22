"""Unit tests for Daily Options Surface (IV30, Skew, IV Rank, UOA) & SEC FTD parser."""

from datetime import date

from bfc.ingest.options_surface import compute_iv_rank, summarize_chain_surface
from bfc.ingest.sec_ftd import parse_ftd_pipe_lines


def test_summarize_chain_surface_computes_iv30_skew_and_uoa():
    tdate = date(2026, 12, 16)
    contracts = [
        # 30D ATM call & put (spot 100)
        {"contract_symbol": "NVDA270115C100", "expiry_date": "2027-01-15", "option_right": "CALL", "strike": 100, "bid": 4.8, "ask": 5.2, "volume": 1200, "open_interest": 300, "iv": 0.42, "underlying_px": 100},
        {"contract_symbol": "NVDA270115P100", "expiry_date": "2027-01-15", "option_right": "PUT", "strike": 100, "bid": 4.9, "ask": 5.1, "volume": 400, "open_interest": 1000, "iv": 0.44, "underlying_px": 100},
        # 30D OTM put & call for skew
        {"contract_symbol": "NVDA270115P90", "expiry_date": "2027-01-15", "option_right": "PUT", "strike": 90, "bid": 1.4, "ask": 1.6, "volume": 300, "open_interest": 800, "iv": 0.50, "underlying_px": 100},
        {"contract_symbol": "NVDA270115C110", "expiry_date": "2027-01-15", "option_right": "CALL", "strike": 110, "bid": 1.3, "ask": 1.5, "volume": 200, "open_interest": 800, "iv": 0.38, "underlying_px": 100},
        # 60D ATM call for term structure
        {"contract_symbol": "NVDA270219C100", "expiry_date": "2027-02-19", "option_right": "CALL", "strike": 100, "bid": 6.8, "ask": 7.2, "volume": 150, "open_interest": 500, "iv": 0.39, "underlying_px": 100},
    ]
    res = summarize_chain_surface(contracts, tdate)
    assert res is not None
    assert res["iv30"] == 0.44
    assert res["iv60"] == 0.39
    assert res["term_slope"] == 0.05  # backwardation
    assert res["skew_25d"] == 0.12    # put skew elevated
    assert res["uoa_score"] > 35.0
    assert len(res["unusual_contracts_json"]) == 1
    assert res["unusual_contracts_json"][0]["vol_oi_ratio"] == 4.0


def test_compute_iv_rank_requires_five_days():
    assert compute_iv_rank(0.45, [0.30, 0.40, 0.45]) is None
    assert compute_iv_rank(0.45, [0.20, 0.30, 0.40, 0.50, 0.60]) == 62.5


def test_parse_ftd_pipe_lines_matches_security_master():
    raw = (
        "SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\n"
        "20261116|67066G104|NVDA|125000|NVIDIA CORP|140.50\n"
        "20261116|999999999|UNKNOWN|50000|NOISE CORP|10.00\n"
    )
    rows = parse_ftd_pipe_lines(raw, {"NVDA": 466})
    assert len(rows) == 1
    cid, iso_dt, sym, cusip, qty, px, val = rows[0]
    assert cid == 466
    assert iso_dt == "2026-11-16"
    assert sym == "NVDA"
    assert qty == 125000
    assert val == 17_562_500.0
