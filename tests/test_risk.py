"""Unit tests for Portfolio Risk, Beta, Correlation Guardrails & Exposure analytics."""

from __future__ import annotations

from bfc.ops.risk import (
    check_entry_guardrails,
    compute_exposure_metrics,
    compute_ols_beta,
    compute_portfolio_beta,
    detect_correlation_clusters,
)


def test_exposure_metrics_and_sector_cap_detection() -> None:
    positions = [
        {"company_id": 1, "ticker": "NVDA", "sector": "Information Technology", "direction": "bearish", "allocated_usd": 20000},
        {"company_id": 2, "ticker": "AMD", "sector": "Information Technology", "direction": "bearish", "allocated_usd": 20000},
        {"company_id": 3, "ticker": "JPM", "sector": "Financials", "direction": "bullish", "allocated_usd": 15000},
    ]
    exp = compute_exposure_metrics(positions, nav_usd=100000, sector_cap_pct=35.0)
    assert exp["long_usd"] == 15000.0
    assert exp["short_usd"] == 40000.0
    assert exp["gross_usd"] == 55000.0
    assert exp["net_usd"] == -25000.0
    assert exp["cash_usd"] == 45000.0
    assert exp["max_sector"] == "Information Technology"
    assert exp["max_sector_pct"] == 40.0
    assert exp["sectors"][0]["breach_cap"] is True
    assert exp["sectors"][1]["breach_cap"] is False


def test_ols_and_portfolio_beta_signed() -> None:
    spy = {f"2026-01-{i:02d}": (0.01 if i % 2 == 0 else -0.008) for i in range(1, 26)}
    # Asset 1 has exact beta = 2.0 vs SPY; Asset 2 has exact beta = 1.0 vs SPY
    a1 = {d: r * 2.0 for d, r in spy.items()}
    a2 = {d: r * 1.0 for d, r in spy.items()}
    assert compute_ols_beta(list(a1.values()), list(spy.values())) == 2.0

    positions = [
        {"company_id": 1, "direction": "bearish", "allocated_usd": 50000},  # -0.5 * 2.0 = -1.0
        {"company_id": 2, "direction": "bullish", "allocated_usd": 25000},  # +0.25 * 1.0 = +0.25
    ]
    p_beta, per_pos = compute_portfolio_beta(positions, 100000, {1: a1, 2: a2}, spy)
    assert per_pos[1] == 2.0
    assert per_pos[2] == 1.0
    assert p_beta == -0.75


def test_correlation_cluster_detection_same_vs_hedged() -> None:
    positions = [
        {"company_id": 1, "ticker": "NVDA", "direction": "bearish", "allocated_usd": 10000},
        {"company_id": 2, "ticker": "AMD", "direction": "bearish", "allocated_usd": 10000},
        {"company_id": 3, "ticker": "AVGO", "direction": "bullish", "allocated_usd": 10000},
    ]
    pair_corrs = {(1, 2): 0.84, (1, 3): 0.72, (2, 3): 0.50}
    clusters = detect_correlation_clusters(positions, pair_corrs, threshold=0.65)
    assert len(clusters) == 2
    assert clusters[0]["ticker_a"] == "NVDA" and clusters[0]["ticker_b"] == "AMD"
    assert clusters[0]["same_direction"] is True
    assert clusters[1]["ticker_a"] == "NVDA" and clusters[1]["ticker_b"] == "AVGO"
    assert clusters[1]["same_direction"] is False


def test_entry_guardrails_sector_and_correlation_caps() -> None:
    open_pos = [
        {"company_id": 1, "ticker": "NVDA", "sector": "Information Technology", "direction": "bearish", "allocated_usd": 15000},
        {"company_id": 2, "ticker": "AMD", "sector": "Information Technology", "direction": "bearish", "allocated_usd": 15000},
    ]
    pair_corrs = {(1, 3): 0.82, (2, 3): 0.80, (1, 4): 0.85, (2, 4): 0.85}

    # 1. Blocked by 35% sector cap on diversified portfolio (30% + 10% = 40% > 35%)
    ok, reason = check_entry_guardrails(
        open_pos,
        candidate_cid=5,
        candidate_sector="Information Technology",
        candidate_direction="bearish",
        candidate_alloc_usd=10000,
        nav_usd=100000,
        pair_corrs=pair_corrs,
        single_sector_mandate=False,
    )
    assert ok is False
    assert reason and "Sector cap" in reason

    # 2. Dedicated single-sector mandate bypasses sector cap, but still respects correlation cluster guard!
    ok2, reason2 = check_entry_guardrails(
        open_pos,
        candidate_cid=3,
        candidate_sector="Information Technology",
        candidate_direction="bearish",
        candidate_alloc_usd=10000,
        nav_usd=100000,
        pair_corrs=pair_corrs,
        single_sector_mandate=True,
        max_corr_peers=2,
        corr_threshold=0.78,
    )
    assert ok2 is False
    assert reason2 and "Correlation cluster" in reason2

    # 3. Opposite-side hedge pair is allowed even when correlated >= 0.78!
    ok3, reason3 = check_entry_guardrails(
        open_pos,
        candidate_cid=4,
        candidate_sector="Industrials",
        candidate_direction="bullish",
        candidate_alloc_usd=10000,
        nav_usd=100000,
        pair_corrs=pair_corrs,
        single_sector_mandate=False,
    )
    assert ok3 is True
    assert reason3 is None
