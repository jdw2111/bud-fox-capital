"""Unit tests for the automated Volatility Regime Alpha model portfolio math & exits."""

from bfc.ops.model_portfolios import (
    compute_position_pnl,
    compute_risk_budget_allocation,
    evaluate_exit_trigger,
)


def test_iron_condor_credit_pnl_and_50pct_profit_take():
    # Entry credit $1.60, max risk $3.40/sh -> $3,400 allocated (10 contracts)
    spec = {"net_credit": 1.60, "max_risk_per_share": 3.40}
    max_ret_pct = (1.60 / 3.40) * 100.0

    # Cost-to-close drops to $0.75 (more than 50% of credit captured) -> profit = $0.85/sh
    ret_pct, pnl_usd, r_mult = compute_position_pnl(
        entry_px=100.0,
        mark_px=101.0,
        direction="bullish",
        structure_kind="iron_condor",
        structure_spec=spec,
        allocated_usd=3400.0,
        stop_loss_pct=50.0,
        spread_mark_value=0.75,
    )
    assert abs(ret_pct - 25.0) < 0.05
    assert abs(pnl_usd - 850.0) < 2.0
    assert r_mult == 0.25

    trig = evaluate_exit_trigger(
        entry_px=100.0,
        mark_px=101.0,
        direction="bullish",
        stop_loss_pct=50.0,
        take_profit_pct=50.0,
        days_held=10.0,
        max_hold_days=45,
        auto_exit_on_reversal=False,
        current_consensus_score=None,
        structure_kind="iron_condor",
        spread_ret_pct=ret_pct,
        spread_max_ret_pct=max_ret_pct,
        min_leg_dte=20,
    )
    assert trig == "vol_take_profit_50pct"

    # Cost-to-close spikes to $3.30 (2x+ credit -> loss > 1x credit) -> stop trigger
    ret_loss, pnl_loss, _ = compute_position_pnl(
        entry_px=100.0,
        mark_px=112.0,
        direction="bullish",
        structure_kind="iron_condor",
        structure_spec=spec,
        allocated_usd=3400.0,
        stop_loss_pct=50.0,
        spread_mark_value=3.30,
    )
    assert ret_loss < -45.0 and pnl_loss < -1600.0
    trig_stop = evaluate_exit_trigger(
        entry_px=100.0,
        mark_px=112.0,
        direction="bullish",
        stop_loss_pct=50.0,
        take_profit_pct=50.0,
        days_held=8.0,
        max_hold_days=45,
        auto_exit_on_reversal=False,
        current_consensus_score=None,
        structure_kind="iron_condor",
        spread_ret_pct=ret_loss,
        spread_max_ret_pct=max_ret_pct,
        min_leg_dte=18,
    )
    assert trig_stop == "vol_stop_loss_2x_credit"


def test_calendar_spread_pnl_dte_exit_and_risk_sizing():
    spec = {"net_debit": 2.50}
    ret_pct, pnl_usd, r_mult = compute_position_pnl(
        entry_px=55.0,
        mark_px=55.5,
        direction="bullish",
        structure_kind="calendar_spread",
        structure_spec=spec,
        allocated_usd=2500.0,
        stop_loss_pct=50.0,
        spread_mark_value=3.75,
    )
    assert ret_pct == 50.0
    assert pnl_usd == 1250.0
    assert r_mult == 0.5

    assert (
        evaluate_exit_trigger(
            entry_px=55.0,
            mark_px=55.5,
            direction="bullish",
            stop_loss_pct=50.0,
            take_profit_pct=50.0,
            days_held=12.0,
            max_hold_days=45,
            auto_exit_on_reversal=False,
            current_consensus_score=None,
            structure_kind="calendar_spread",
            spread_ret_pct=50.0,
            min_leg_dte=14,
        )
        == "vol_take_profit"
    )
    assert (
        evaluate_exit_trigger(
            entry_px=55.0,
            mark_px=55.5,
            direction="bullish",
            stop_loss_pct=50.0,
            take_profit_pct=50.0,
            days_held=20.0,
            max_hold_days=45,
            auto_exit_on_reversal=False,
            current_consensus_score=None,
            structure_kind="calendar_spread",
            spread_ret_pct=10.0,
            min_leg_dte=4,
        )
        == "expiry_management_dte5"
    )

    alloc = compute_risk_budget_allocation(
        nav_usd=100000.0,
        cash_usd=50000.0,
        capital_cap_pct=6.0,
        stop_loss_pct=50.0,
        structure_kind="iron_condor",
    )
    assert 1000.0 <= alloc <= 6000.0
