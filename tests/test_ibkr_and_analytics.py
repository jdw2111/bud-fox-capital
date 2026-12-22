"""Unit tests for IBKR safety guards, BAG combo specs, Comparison math & Attribution."""

from __future__ import annotations

import pytest

from bfc.config import Settings
from bfc.ops.alpaca import AlpacaAccountRouter, build_alpaca_mleg_payload, format_occ_option_symbol
from bfc.ops.analytics import aggregate_attribution_buckets, compute_pearson_corr
from bfc.ops.ibkr import build_combo_legs_spec, format_order_ref, normalize_ibkr_expiry, validate_order_safety


def test_ibkr_paper_safety_guards() -> None:
    # Paper mode passes on port 4002 with DU* paper account
    ok, err = validate_order_safety(
        trading_mode="paper",
        live_trading_enabled=False,
        port=4002,
        account_id="DU1234567",
        source_type="model_portfolio",
        notional_usd=8000,
        max_order_usd=25000,
        daily_orders_submitted=3,
        max_daily_orders=40,
        kill_switch=False,
    )
    assert ok is True and err is None

    # Paper mode MUST reject live port 4001
    ok2, err2 = validate_order_safety(
        trading_mode="paper",
        live_trading_enabled=False,
        port=4001,
        account_id="DU1234567",
        source_type="approval",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=False,
    )
    assert ok2 is False and err2 and "live IBKR port" in err2

    # Paper mode MUST reject live U* account prefix
    ok3, err3 = validate_order_safety(
        trading_mode="paper",
        live_trading_enabled=False,
        port=4002,
        account_id="U9876543",
        source_type="approval",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=False,
    )
    assert ok3 is False and err3 and "DU*" in err3


def test_ibkr_live_human_gate_and_kill_switch() -> None:
    # Live mode permanently blocks automated model portfolios
    ok, err = validate_order_safety(
        trading_mode="live",
        live_trading_enabled=True,
        port=4001,
        account_id="U9876543",
        source_type="model_portfolio",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=False,
        live_confirmed=True,
    )
    assert ok is False and err and "strictly paper-only" in err

    # Live mode requires explicit human live_confirmed=True
    ok2, err2 = validate_order_safety(
        trading_mode="live",
        live_trading_enabled=True,
        port=4001,
        account_id="U9876543",
        source_type="approval",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=False,
        live_confirmed=False,
    )
    assert ok2 is False and err2 and "human confirmation" in err2

    # Kill switch blocks EVERYTHING even when all other checks pass
    ok3, err3 = validate_order_safety(
        trading_mode="live",
        live_trading_enabled=True,
        port=4001,
        account_id="U9876543",
        source_type="approval",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=True,
        live_confirmed=True,
    )
    assert ok3 is False and err3 and "Kill Switch" in err3

    # Human-confirmed approval in live mode with U* account passes!
    ok4, err4 = validate_order_safety(
        trading_mode="live",
        live_trading_enabled=True,
        port=4001,
        account_id="U9876543",
        source_type="approval",
        notional_usd=5000,
        max_order_usd=25000,
        daily_orders_submitted=0,
        max_daily_orders=40,
        kill_switch=False,
        live_confirmed=True,
    )
    assert ok4 is True and err4 is None


def test_ibkr_combo_legs_and_order_ref() -> None:
    assert format_order_ref("model_portfolio", "big3_options_050") == "bfc_m:big3_options_050"
    assert normalize_ibkr_expiry("2027-01-22") == "20270122"
    legs = build_combo_legs_spec(
        "NVDA",
        [
            {"side": "BUY", "right": "PUT", "strike": 120, "expiry": "2027-01-22", "mid": 8.0},
            {"side": "SELL", "right": "PUT", "strike": 110, "expiry": "2027-01-22", "mid": 4.43},
        ],
    )
    assert len(legs) == 2
    assert legs[0]["right"] == "P" and legs[0]["expiry"] == "20270122"
    with pytest.raises(ValueError):
        build_combo_legs_spec("NVDA", [{"side": "BUY", "right": "CALL", "strike": 120, "expiry": "2027-01-22"}])


def test_pearson_corr_and_attribution_buckets() -> None:
    xs = [0.01 * (i % 3 - 1) + 0.002 * i for i in range(25)]
    ys = [x * 1.5 for x in xs]
    zs = [-x for x in xs]
    assert compute_pearson_corr(xs, ys) == 1.0
    assert compute_pearson_corr(xs, zs) == -1.0

    positions = [
        {"sector": "Technology", "status": "open", "unrealized_usd": 1200, "unrealized_pct": 12.0, "r_multiple": 1.5, "allocated_usd": 10000},
        {"sector": "Technology", "status": "closed", "realized_usd": -400, "realized_pct": -4.0, "r_multiple": -0.5, "allocated_usd": 10000},
        {"sector": "Crypto", "status": "open", "unrealized_usd": 2500, "unrealized_pct": 20.0, "r_multiple": 2.0, "allocated_usd": 12500},
    ]
    buckets = aggregate_attribution_buckets(positions, lambda p: p["sector"])
    assert buckets[0]["label"] == "Crypto" and buckets[0]["pnl_usd"] == 2500.0 and buckets[0]["win_rate_pct"] == 100.0
    assert buckets[1]["label"] == "Technology" and buckets[1]["pnl_usd"] == 800.0 and buckets[1]["win_rate_pct"] == 50.0


def test_alpaca_occ_symbol_and_mleg_payload() -> None:
    assert format_occ_option_symbol("NVDA", "2027-01-22", "PUT", 120.0) == "NVDA270122P00120000"
    assert format_occ_option_symbol("INTC", "2027-01-22", "CALL", 52.5) == "INTC270122C00052500"
    payload = build_alpaca_mleg_payload(
        ticker="NVDA",
        legs=[
            {"side": "BUY", "right": "PUT", "strike": 120.0, "expiry": "2027-01-22"},
            {"side": "SELL", "right": "PUT", "strike": 110.0, "expiry": "2027-01-22"},
        ],
        qty=4,
        limit_price=3.60,
        client_order_id="bfc_m:big3_options_050_NVDA",
    )
    assert payload["order_class"] == "mleg"
    assert payload["qty"] == "4"
    assert payload["type"] == "limit"
    assert payload["limit_price"] == "3.6"
    assert payload["legs"][0]["symbol"] == "NVDA270122P00120000"
    assert payload["legs"][0]["position_intent"] == "buy_to_open"
    assert payload["legs"][1]["symbol"] == "NVDA270122P00110000"
    assert payload["legs"][1]["position_intent"] == "sell_to_open"


def test_alpaca_account_router_3_slots_isolation() -> None:
    s = Settings(
        ALPACA_API_KEY="PK_SLOT_1_TEST",
        ALPACA_API_SECRET="SEC_SLOT_1_TEST",
        ALPACA_SLOT_1_MODEL="big3_options_050",
        ALPACA_API_KEY_2="PK_SLOT_2_TEST",
        ALPACA_API_SECRET_2="SEC_SLOT_2_TEST",
        ALPACA_SLOT_2_MODEL="manual",
        ALPACA_API_KEY_3="PK_SLOT_3_TEST",
        ALPACA_API_SECRET_3="SEC_SLOT_3_TEST",
        ALPACA_SLOT_3_MODEL="all_models",
    )
    router = AlpacaAccountRouter(s)
    assert len(router.configured_slots) == 3
    assert router.bridge_for_model("big3_options_050").slot_label == "Account #1"
    assert router.bridge_for_manual().slot_label == "Account #2"
    assert router.bridge_for_all_models().slot_label == "Account #3"
    # Automated model without dedicated slot must NEVER touch Account #2 (manual)!
    assert router.bridge_for_model("sniper_062") is None
    assert router.bridge_for_model("sniper_062", fallback_default=True).slot_label == "Account #3"
