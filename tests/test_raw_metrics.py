"""Unit tests for real-time Raw Metrics & Float/Unlock helper calculations."""

from __future__ import annotations

from datetime import date

from bfc.ops.raw_metrics import _pct_from_ratio, _safe_float, compute_lockup_status


def test_compute_lockup_status_windows() -> None:
    today = date(2026, 12, 18)

    # SPCX IPO 2026-06-12 -> 180d lockup expired 2026-12-09 (9 days ago -> active_unlock_window!)
    spcx = compute_lockup_status("2026-06-12", today=today)
    assert spcx is not None
    assert spcx["lockup_180_date"] == "2026-12-09"
    assert spcx["days_to_lockup_180"] == -9
    assert spcx["status"] == "active_unlock_window"

    # Brand new IPO 2026-10-01 -> still pre-lockup
    fresh = compute_lockup_status("2026-10-01", today=today)
    assert fresh is not None
    assert fresh["status"] == "pre_lockup"
    assert fresh["days_to_lockup_180"] > 0

    # Seasoned company (NVDA 1999-01-22)
    nvda = compute_lockup_status("1999-01-22", today=today)
    assert nvda is not None
    assert nvda["status"] == "seasoned"

    assert compute_lockup_status(None, today=today) is None


def test_safe_float_and_pct() -> None:
    assert _safe_float("12.5") == 12.5
    assert _safe_float("") is None
    assert _safe_float(float("nan")) is None
    assert _pct_from_ratio(0.5674, 1) == 56.7
    assert _pct_from_ratio(None) is None
