"""Unit tests for SEC Filing Intelligence (Lazy Prices QoQ diffs, 1536-dim hashing, dilution parser)."""

import math

from bfc.ingest.sec_intelligence import (
    chunk_filing_text,
    compute_text_diff_metrics,
    embed_text_1536,
    parse_dilution_metadata,
)


def test_text_diff_detects_risk_and_dilution_changes():
    prev = (
        "Revenue grew steadily across our North America enterprise segment. "
        "We expect normal operating margins and stable supply chain conditions across our key semiconductor vendors."
    )
    new = (
        "Revenue grew steadily across our North America enterprise segment. "
        "During the quarter we received an SEC subpoena and identified a material weakness in internal controls. "
        "Additionally, we entered an at-the-market equity distribution agreement under our Form S-3 shelf registration."
    )
    m = compute_text_diff_metrics(prev, new)
    assert m["novelty_score"] > 20.0
    assert m["risk_word_delta"] >= 2
    assert m["dilution_flag"] is True
    assert len(m["added_excerpts"]) >= 1


def test_embed_text_1536_unit_norm_and_similarity():
    v1 = embed_text_1536("clinical hold FDA phase 3 biotech cash runway dilution")
    v2 = embed_text_1536("FDA clinical hold phase 3 biotech cash runway risk")
    v3 = embed_text_1536("crude oil refinery crack spread pipeline throughput")
    assert len(v1) == 1536
    norm1 = math.sqrt(sum(x * x for x in v1))
    assert abs(norm1 - 1.0) < 1e-4
    sim_close = sum(a * b for a, b in zip(v1, v2))
    sim_far = sum(a * b for a, b in zip(v1, v3))
    assert sim_close > sim_far + 0.2


def test_parse_dilution_metadata_extracts_shelf_amount_and_atm():
    txt = (
        "PROSPECTUS SUPPLEMENT (To Prospectus dated May 1, 2025). "
        "We have entered into an at-the-market sales agreement to offer up to $250.5 million "
        "of shares of our common stock from time to time."
    )
    meta = parse_dilution_metadata("424B5", txt)
    assert meta["is_atm_program"] is True
    assert meta["offering_usd"] == 250_500_000.0
    assert meta["is_earnings_8k"] is False

    meta_8k = parse_dilution_metadata("8-K", "Item 2.02 Results of Operations and Financial Condition. Q3 EPS beat.")
    assert meta_8k["is_earnings_8k"] is True


def test_chunk_filing_text_respects_bounds():
    text = ("Enterprise cloud margins expanded due to AI accelerator utilization. " * 120).strip()
    chunks = chunk_filing_text(text, chunk_chars=1200, overlap=150, max_chunks=4)
    assert 1 < len(chunks) <= 4
    assert all(len(c) <= 1200 for c in chunks)
