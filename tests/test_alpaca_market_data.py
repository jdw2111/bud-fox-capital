"""Unit tests for Alpaca Real-Time Market Data (SIP Equities + OPRA Options)."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from bfc.ops.alpaca_market_data import (
    _ENTITLEMENT_CACHE,
    fetch_live_equity_quotes,
    fetch_live_option_quotes,
    is_us_market_open_window,
    parse_equity_snapshot,
    parse_option_snapshot,
    price_live_vertical_spread,
    probe_alpaca_market_data_entitlement,
)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_parse_equity_snapshot_tight_sip_vs_wide_iex() -> None:
    sip_snap = {
        "latestQuote": {"bp": 123.25, "ap": 123.29, "t": "2026-12-16T15:30:00Z"},
        "latestTrade": {"p": 123.26, "t": "2026-12-16T15:29:59Z"},
        "prevDailyBar": {"c": 120.0},
    }
    q = parse_equity_snapshot("NVDA", sip_snap, feed="sip")
    assert q["quote_usable"] is True
    assert q["mid"] == 123.27
    assert q["mark_px"] == 123.27
    assert q["spread_bps"] is not None and q["spread_bps"] < 5.0
    assert q["day_chg_pct"] == 2.72

    # Wide after-hours IEX spread (>5%) must safely fall back to latestTrade.p
    wide_iex = {
        "latestQuote": {"bp": 117.91, "ap": 130.14, "t": "2026-12-16T21:00:00Z"},
        "latestTrade": {"p": 123.27, "t": "2026-12-16T21:26:14Z"},
        "dailyBar": {"c": 123.06},
    }
    q2 = parse_equity_snapshot("NVDA", wide_iex, feed="iex")
    assert q2["quote_usable"] is False
    assert q2["mark_px"] == 123.27


def test_fetch_live_equity_quotes_falls_back_sip_to_iex() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        feed = req.url.params.get("feed")
        calls.append(str(feed))
        if feed == "sip":
            return httpx.Response(403, json={"message": "subscription does not permit querying recent SIP data"})
        return httpx.Response(
            200,
            json={
                "SPY": {
                    "latestQuote": {"bp": 600.0, "ap": 600.1, "t": "2026-12-16T15:00:00Z"},
                    "latestTrade": {"p": 600.05},
                }
            },
        )

    with _mock_client(handler) as cli:
        quotes, feed = fetch_live_equity_quotes("PK_TEST", "SECRET", ["SPY"], prefer_sip=True, client=cli)

    assert calls == ["sip", "iex"]
    assert feed == "iex"
    assert quotes["SPY"]["mark_px"] == 600.05


def test_price_live_vertical_spread_opra_and_fallback() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("feed") == "opra":
            return httpx.Response(
                200,
                json={
                    "snapshots": {
                        "NVDA270122C00120000": {
                            "latestQuote": {"bp": 8.40, "ap": 8.60, "t": "2026-12-16T15:30:00Z"},
                            "greeks": {"delta": 0.56, "theta": -0.08},
                            "impliedVolatility": 0.44,
                        },
                        "NVDA270122C00130000": {
                            "latestQuote": {"bp": 4.10, "ap": 4.30, "t": "2026-12-16T15:30:00Z"},
                            "greeks": {"delta": 0.34, "theta": -0.06},
                            "impliedVolatility": 0.42,
                        },
                    }
                },
            )
        return httpx.Response(404)

    legs = [
        {"side": "BUY", "expiry": "2027-01-22", "right": "C", "strike": 120},
        {"side": "SELL", "expiry": "2027-01-22", "right": "C", "strike": 130},
    ]
    with _mock_client(handler) as cli:
        sp = price_live_vertical_spread("PK_TEST", "SECRET", "NVDA", legs, prefer_opra=True, client=cli)

    assert sp is not None
    assert sp["feed"] == "opra"
    # Buy mid = 8.50, Sell mid = 4.20 -> mid_debit = 4.30
    assert sp["mid_debit"] == 4.30
    # Buy ask = 8.60, Sell bid = 4.10 -> natural_debit = 4.50
    assert sp["natural_debit"] == 4.50
    # Liquidation = buy bid (8.40) - sell ask (4.30) = 4.10
    assert sp["liq_value"] == 4.10
    assert sp["spread_width"] == 10.0
    assert sp["max_profit_at_mid"] == 5.70
    assert sp["buy_leg"]["delta"] == 0.56


def test_probe_entitlement_detects_opra_agreement_needed() -> None:
    _ENTITLEMENT_CACHE.clear()

    def handler(req: httpx.Request) -> httpx.Response:
        if "/v2/stocks/snapshots" in req.url.path:
            return httpx.Response(
                200,
                json={"SPY": {"latestQuote": {"bp": 600.0, "ap": 600.02, "t": "2026-12-16T15:00:00Z"}}},
            )
        return httpx.Response(403, json={"message": "OPRA agreement is not signed"})

    with _mock_client(handler) as cli:
        res = probe_alpaca_market_data_entitlement("PK_TEST_OPRA", "SECRET", force_refresh=True, client=cli)

    assert res["sip_enabled"] is True
    assert res["opra_enabled"] is False
    assert res["needs_opra_agreement"] is True
    assert res["algo_trader_plus_active"] is False
    assert res["stocks_feed"] == "sip"
    assert res["options_feed"] == "indicative"


def test_parse_option_snapshot_and_fallback() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("feed") == "opra":
            return httpx.Response(403, json={"message": "OPRA agreement is not signed"})
        return httpx.Response(
            200,
            json={
                "snapshots": {
                    "SPY270115C00600000": {
                        "latestQuote": {"bp": 12.0, "ap": 12.4, "t": "2026-12-16T15:00:00Z"},
                        "latestTrade": {"p": 12.2},
                    }
                }
            },
        )

    with _mock_client(handler) as cli:
        qs, feed = fetch_live_option_quotes("PK_TEST", "SECRET", ["SPY270115C00600000"], prefer_opra=True, client=cli)

    assert feed == "indicative"
    assert qs["SPY270115C00600000"]["mid"] == 12.2

    parsed = parse_option_snapshot("SPY270115C00600000", {"latestTrade": {"p": 5.5}}, feed="opra")
    assert parsed["mid"] == 5.5


def test_us_market_open_window() -> None:
    # Wednesday 2026-12-16 15:00 UTC = 10:00 AM ET -> OPEN
    assert is_us_market_open_window(datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)) is True
    # Wednesday 2026-12-16 22:00 UTC = 5:00 PM ET -> CLOSED
    assert is_us_market_open_window(datetime(2026, 12, 16, 22, 0, tzinfo=timezone.utc)) is False
    # Saturday 2026-12-19 15:00 UTC -> CLOSED
    assert is_us_market_open_window(datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)) is False


def test_platform_sip_shared_while_member_execution_isolated() -> None:
    from bfc.config import Settings
    from bfc.ops.alpaca import AlpacaPaperBridge
    from bfc.ops.alpaca_market_data import resolve_platform_market_data_credentials

    # Platform has Bud's Algo Trader Plus (SIP + OPRA) keys; Harry has his own free paper key
    cfg = Settings(
        ALPACA_API_KEY="PK_PLATFORM_SIP",
        ALPACA_API_SECRET="SEC_PLATFORM_SIP",
        ALPACA_BASE_URL="https://paper-api.alpaca.markets",
    )
    harry_bridge = AlpacaPaperBridge(
        cfg,
        api_key="PK_HARRY_FREE",
        api_secret="SEC_HARRY_FREE",
        slot_label="Harry Manual",
        bound_model="manual",
    )
    # Trade execution MUST use Harry's own isolated paper credentials
    assert harry_bridge._headers()["APCA-API-KEY-ID"] == "PK_HARRY_FREE"
    assert harry_bridge._headers()["APCA-API-SECRET-KEY"] == "SEC_HARRY_FREE"
    # Market data quotes MUST use Bud's platform-shared Algo Trader Plus SIP+OPRA feed
    assert harry_bridge._data_credentials() == ("PK_PLATFORM_SIP", "SEC_PLATFORM_SIP")

    # Fallback works cleanly if platform env is empty
    empty_cfg = Settings(ALPACA_API_KEY="", ALPACA_API_SECRET="")
    assert resolve_platform_market_data_credentials(empty_cfg, "PK_HARRY_FREE", "SEC_HARRY_FREE") == (
        "PK_HARRY_FREE",
        "SEC_HARRY_FREE",
    )


def test_parse_occ_symbol_details_and_daily_bar_fields() -> None:
    from bfc.ops.alpaca_market_data import parse_occ_symbol_details

    assert parse_occ_symbol_details("NVDA270122C00120000") == ("2027-01-22", "C", 120.0)
    assert parse_occ_symbol_details("SPY270319P00712500") == ("2027-03-19", "P", 712.5)
    assert parse_occ_symbol_details("INVALID") is None

    snap = {
        "latestQuote": {"bp": 714.20, "ap": 714.24, "t": "2026-12-17T20:00:00Z"},
        "latestTrade": {"p": 714.22, "t": "2026-12-17T20:00:00Z"},
        "dailyBar": {"o": 702.0, "h": 715.1, "l": 701.5, "c": 714.2, "v": 42000000, "vw": 709.85},
        "prevDailyBar": {"c": 696.31},
    }
    q = parse_equity_snapshot("SPY", snap, feed="sip")
    assert q["mark_px"] == 714.22
    assert q["day_open"] == 702.0
    assert q["day_high"] == 715.1
    assert q["day_low"] == 701.5
    assert q["day_volume"] == 42000000
    assert q["day_vwap"] == 709.85
