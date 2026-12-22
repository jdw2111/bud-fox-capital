"""Unit tests for Self-Improvement Engine v1 (calibration, Brier, IC, Bayesian weights)."""

from bfc.ops.learning import (
    _deterministic_postmortem,
    apply_calibrated_confidence,
    compute_bayesian_weight,
    compute_brier_score,
    compute_confidence_calibration_ratio,
    compute_information_coefficient,
)


def test_brier_score_perfect_and_random():
    assert compute_brier_score([]) is None
    # Perfect confident predictions -> very low Brier
    assert compute_brier_score([(0.95, 1), (0.05, 0)]) == 0.0025
    # 50/50 coin flip -> 0.25
    assert compute_brier_score([(0.5, 1), (0.5, 0)]) == 0.25


def test_information_coefficient_directionality():
    assert compute_information_coefficient([(0.5, 1.0), (0.8, 2.0)]) is None
    ic_pos = compute_information_coefficient([(0.9, 10.0), (0.5, 4.0), (-0.4, -3.0), (-0.8, -9.0)])
    assert ic_pos is not None and ic_pos > 0.95
    ic_neg = compute_information_coefficient([(0.9, -10.0), (0.5, -4.0), (-0.4, 3.0), (-0.8, 9.0)])
    assert ic_neg is not None and ic_neg < -0.95


def test_bayesian_weight_guards_small_samples_and_rewards_edge():
    # Below min_samples=15 -> stays strictly at current weight (no overfitting)
    assert compute_bayesian_weight(1.2, hit_rate=0.90, ic=0.50, sample_count=10) == 1.2
    # Strong edge with 60 samples -> rewarded above prior
    w_high = compute_bayesian_weight(1.0, hit_rate=0.68, ic=0.25, sample_count=60)
    assert 1.25 <= w_high <= 1.85
    # Poor edge with 60 samples -> dampened, but never zeroed out
    w_low = compute_bayesian_weight(1.0, hit_rate=0.32, ic=-0.20, sample_count=60)
    assert 0.35 <= w_low <= 0.75


def test_confidence_calibration_shrinks_overconfidence():
    # Overconfident LLM: states 0.80, actually hits 0.55 across 40 calls -> dampened below 1.0
    ratio = compute_confidence_calibration_ratio(0.80, 0.55, sample_count=40)
    assert 0.70 <= ratio < 0.92
    cal = apply_calibrated_confidence(0.80, ratio)
    assert 0.55 <= cal < 0.75


def test_deterministic_postmortem_formats_miss_and_win():
    root, lesson = _deterministic_postmortem(
        {
            "ticker": "NVDA",
            "desk_code": "fundamentals",
            "sector": "Information Technology",
            "outcome_kind": "big_miss",
            "original_stance": 1,
            "original_confidence": 0.78,
            "realized_dir_return_pct": -14.2,
            "invalidation_rule": "Close below 200D SMA",
        }
    )
    assert "NVDA" in root and "-14.2%" in root
    assert "Information Technology" in lesson
