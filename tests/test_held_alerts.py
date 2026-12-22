"""Unit tests for zero-noise held-position instant alerts."""

from __future__ import annotations

from bfc.ops.held_alerts import build_held_alert_email_html


def test_build_held_alert_email_html() -> None:
    alerts = [
        {
            "ticker": "CAT",
            "severity": "warn",
            "title": "[MY BOOK] CAT spread hit 65% of Max Profit (+$1,180)",
            "detail": "call spread marked $11.85 -> $23.65 (+99.6%).",
        },
        {
            "ticker": "META",
            "severity": "critical",
            "title": "[MY BOOK] META (Meta Platforms) filed SEC 8-K",
            "detail": "Filed 2026-12-18 — Material agreement announced.",
        },
    ]
    subj, html = build_held_alert_email_html("bud", alerts)
    assert "CAT" in subj and "META" in subj
    assert "2 events" in subj
    assert "INSTANT BOOK ALERT" in html
    assert "CAT spread hit 65%" in html
    assert "filed SEC 8-K" in html
