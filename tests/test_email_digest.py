"""Unit tests for the session-aware email digest builder."""

from __future__ import annotations

from bfc.ops.email_digest import (
    _classify_session_kind,
    _fmt_pct,
    _fmt_signed_usd,
    _fmt_usd,
    _pct_color,
    _section_head,
)


def test_classify_session_kind() -> None:
    assert _classify_session_kind("Pre-Market Briefing") == "premarket"
    assert _classify_session_kind("Morning Briefing") == "premarket"
    assert _classify_session_kind("Into the Open") == "premarket"
    assert _classify_session_kind("Post-Close Recap") == "postclose"
    assert _classify_session_kind("Daily Briefing") == "postclose"
    assert _classify_session_kind("Weekly Executive Review") == "weekly"
    assert _classify_session_kind("Sunday Review") == "weekly"


def test_email_formatting_helpers() -> None:
    assert _fmt_usd(None) == "-"
    assert _fmt_usd(98236.68) == "$98.2K"
    assert _fmt_usd(1_500_000) == "$1.5M"
    assert _fmt_usd(-2_500_000_000) == "-$2.50B"
    assert _fmt_usd(450) == "$450"

    assert _fmt_signed_usd(None) == "-"
    assert _fmt_signed_usd(1250.4) == "+$1,250"
    assert _fmt_signed_usd(-432.1) == "-$432"

    assert _fmt_pct(None) == "-"
    assert _fmt_pct(1.234) == "+1.23%"
    assert _fmt_pct(-0.5, 1) == "-0.5%"

    assert _pct_color(1.0) == "#34d399"
    assert _pct_color(-1.0) == "#f87171"
    assert _pct_color(1.0, invert=True) == "#f87171"
    assert _pct_color(-1.0, invert=True) == "#34d399"
    assert _pct_color(None) == "#8ea4b8"

    head = _section_head("My Book & Mandate", "Capital-Preserving")
    assert "My Book &amp; Mandate" in head
    assert "Capital-Preserving" in head
