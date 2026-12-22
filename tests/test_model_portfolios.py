"""Unit tests for Automated Model Paper Portfolios PnL & exit rules."""

from bfc.ops.model_portfolios import compute_position_pnl, evaluate_exit_trigger


def test_equity_long_and_short_pnl_and_r_multiple() -> None:
    ret, usd, r = compute_position_pnl(
        entry_px=100.0,
        mark_px=112.0,
        direction="bullish",
        structure_kind="equity_long",
        structure_spec={},
        allocated_usd=10000.0,
        stop_loss_pct=6.0,
    )
    assert ret == 12.0
    assert usd == 1200.0
    assert r == 2.0

    ret_s, usd_s, r_s = compute_position_pnl(
        entry_px=100.0,
        mark_px=94.0,
        direction="bearish",
        structure_kind="equity_short",
        structure_spec={},
        allocated_usd=10000.0,
        stop_loss_pct=6.0,
    )
    assert ret_s == 6.0
    assert usd_s == 600.0
    assert r_s == 1.0


def test_spread_pnl_is_quote_based_and_bounded_by_debit_and_max_profit() -> None:
    spec = {"width": 10.0, "net_debit": 4.0, "max_profit": 6.0}
    # Without a real option quote, NEVER fabricate synthetic P&L
    ret_none, usd_none, r_none = compute_position_pnl(
        entry_px=100.0,
        mark_px=101.0,
        direction="bullish",
        structure_kind="call_spread",
        structure_spec=spec,
        allocated_usd=4000.0,
        stop_loss_pct=8.0,
        spread_mark_value=None,
    )
    assert (ret_none, usd_none, r_none) == (0.0, 0.0, 0.0)

    # Real quote at $0.00 -> max loss capped at -100% of debit (-1.0R)
    ret_loss, usd_loss, r_loss = compute_position_pnl(
        entry_px=100.0,
        mark_px=70.0,
        direction="bullish",
        structure_kind="call_spread",
        structure_spec=spec,
        allocated_usd=4000.0,
        stop_loss_pct=8.0,
        spread_mark_value=0.0,
    )
    assert ret_loss == -100.0
    assert usd_loss == -4000.0
    assert r_loss == -1.0

    # Real quote at $10.00 full width -> capped at max_profit / debit = +150%
    ret_win, usd_win, r_win = compute_position_pnl(
        entry_px=100.0,
        mark_px=140.0,
        direction="bullish",
        structure_kind="call_spread",
        structure_spec=spec,
        allocated_usd=4000.0,
        stop_loss_pct=8.0,
        spread_mark_value=10.0,
    )
    assert ret_win == 150.0
    assert usd_win == 6000.0
    assert r_win == 1.5


def test_evaluate_exit_triggers() -> None:
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=91.5,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=5,
            max_hold_days=45,
            auto_exit_on_reversal=True,
            current_consensus_score=0.40,
        )
        == "stop_loss"
    )
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=121.0,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=10,
            max_hold_days=45,
            auto_exit_on_reversal=True,
            current_consensus_score=0.50,
        )
        == "take_profit"
    )
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=102.0,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=46,
            max_hold_days=45,
            auto_exit_on_reversal=True,
            current_consensus_score=0.50,
        )
        == "max_hold_days"
    )
    assert (
        evaluate_exit_trigger(
            entry_px=100.0,
            mark_px=101.0,
            direction="bullish",
            stop_loss_pct=8.0,
            take_profit_pct=20.0,
            days_held=4,
            max_hold_days=45,
            auto_exit_on_reversal=True,
            current_consensus_score=-0.35,
        )
        == "consensus_reversal"
    )


def test_smart_money_signals_rank_and_block_value_traps():
    from bfc.ops.model_portfolios import _compute_smart_money_signals

    class _FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __init__(self):
            self.calls = 0

        def execute(self, _sql):
            self.calls += 1
            if self.calls == 1:
                # Form 4 insider buys
                return _FakeResult([
                    {"company_id": 1, "distinct_insiders": 3, "total_buy_usd": 18_000_000.0, "latest_buy_date": "2026-12-10"},
                    {"company_id": 2, "distinct_insiders": 1, "total_buy_usd": 500_000.0, "latest_buy_date": "2026-12-10"},
                    {"company_id": 3, "distinct_insiders": 2, "total_buy_usd": 10_000_000.0, "latest_buy_date": "2026-12-10"},
                ])
            # Elite 13F multi-fund adds
            return _FakeResult([
                {"company_id": 1, "total_funds": 12, "adding_funds": 11, "combined_val_usd": 5e9},
                {"company_id": 2, "total_funds": 10, "adding_funds": 4, "combined_val_usd": 1e9},
                {"company_id": 3, "total_funds": 9, "adding_funds": 6, "combined_val_usd": 2e9},
            ])

    global_signals = {
        1: {"ticker": "CAT", "sector": "Industrials", "consensus_score": 0.65, "bull_desks": 6, "bear_desks": 1, "total_desks": 7},
        2: {"ticker": "AMT", "sector": "Real Estate", "consensus_score": 0.30, "bull_desks": 5, "bear_desks": 2, "total_desks": 7},
        3: {"ticker": "TRAP", "sector": "Healthcare", "consensus_score": -0.35, "bull_desks": 1, "bear_desks": 5, "total_desks": 6},
    }
    sigs = _compute_smart_money_signals(_FakeConn(), global_signals)

    # Value trap with bearish AI consensus must be excluded
    assert 3 not in sigs
    assert 1 in sigs and 2 in sigs
    # Stronger dual-signal candidate ranks cleanly higher without ceiling saturation
    assert sigs[1]["consensus_score"] > sigs[2]["consensus_score"]
    assert sigs[2]["consensus_score"] < 0.80
    assert "Form 4: 3 insider(s) bought $18.00M" in sigs[1]["smart_money_note"]
    assert "13F: 11/12 elite funds adding" in sigs[1]["smart_money_note"]
    assert "AI gate +0.65" in sigs[1]["smart_money_note"]

