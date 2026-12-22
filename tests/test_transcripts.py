"""Unit tests for Earnings Call Transcripts parser & tone/guidance analyzer."""

from bfc.ingest.transcripts import analyze_transcript_tone, format_transcript_payload


def test_format_transcript_payload_handles_speaker_array_and_strings():
    arr = [
        {"speaker": "Jensen Huang", "content": "Demand for Blackwell is extraordinary and accelerating."},
        {"speaker": "Colette Kress", "content": "We are raising our guidance for full-year gross margin expansion."},
    ]
    txt, spks = format_transcript_payload(arr)
    assert spks == 2
    assert "Jensen Huang:" in txt and "Colette Kress:" in txt

    plain, spks2 = format_transcript_payload("Prepared remarks and Q&A summary.")
    assert spks2 == 1 and "Prepared remarks" in plain


def test_analyze_transcript_tone_distinguishes_bullish_raise_vs_headwinds():
    bull = (
        "Good afternoon. We delivered record revenue and strong momentum across enterprise AI. "
        "Because of accelerating demand and backlog grew 45%, we are raising our guidance for the full year "
        "and expect continued margin expansion and robust demand into next quarter."
    )
    res_b = analyze_transcript_tone(bull)
    assert res_b["tone_score"] > 35.0
    assert res_b["guidance_raised_flag"] is True
    assert len(res_b["key_quotes_json"]) >= 1

    bear = (
        "We experienced macro headwinds, softness in enterprise orders, elongated sales cycles, "
        "and inventory digestion across distributors. Given margin pressure and uncertainty, "
        "we are lowering our guidance and initiating restructuring."
    )
    res_s = analyze_transcript_tone(bear)
    assert res_s["tone_score"] < -35.0
    assert res_s["guidance_raised_flag"] is False
    assert res_s["uncertainty_hits"] >= 2
