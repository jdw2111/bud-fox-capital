"""Real-Time Alpaca Market Data Client (SIP Equities + OPRA Options) & Intraday Position Monitor.

Uses Alpaca's unified Market Data API (`https://data.alpaca.markets`) with the
exact same API keys as `AlpacaPaperBridge`:
  - **Algo Trader Plus ($99/mo):** automatically queries real-time consolidated
    `feed=sip` (all US stock exchanges) and `feed=opra` (live OPRA NBBO + Greeks).
  - **Automatic graceful fallback:** if SIP or OPRA returns HTTP 403 (before
    subscription activation or OPRA subscriber agreement), falls back cleanly to
    `feed=iex` (equities) and `feed=indicative` (options) while reporting exact
    entitlement status (`sip_error`, `opra_error`) to the UI.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.alpaca import AlpacaAccountRouter, format_occ_option_symbol
from bfc.ops.model_portfolios import compute_position_pnl, evaluate_exit_trigger

log = logging.getLogger("bfc.ops.alpaca_market_data")

ALPACA_DATA_BASE = "https://data.alpaca.markets"
ET_TZ = ZoneInfo("America/New_York")

# Lightweight per-key entitlement cache (60s TTL) so UI/order calls don't spam probe endpoints.
_ENTITLEMENT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ENTITLEMENT_TTL_SEC = 60.0


def is_us_market_open_window(now_utc: datetime | None = None) -> bool:
    """Returns True during US regular equity/options market hours (Mon-Fri 09:30-16:05 ET)."""
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(ET_TZ)
    if dt.weekday() >= 5:
        return False
    mins = dt.hour * 60 + dt.minute
    return (9 * 60 + 30) <= mins <= (16 * 60 + 5)


def _headers(api_key: str, api_secret: str) -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": api_key.strip(),
        "APCA-API-SECRET-KEY": api_secret.strip(),
        "Accept": "application/json",
    }


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f == f else None  # NaN guard
    except (TypeError, ValueError):
        return None


def _extract_error_msg(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("message"):
            return str(data["message"])[:200]
    except Exception:  # noqa: BLE001
        pass
    return (resp.text or f"HTTP {resp.status_code}")[:200]


def probe_alpaca_market_data_entitlement(
    api_key: str,
    api_secret: str,
    *,
    force_refresh: bool = False,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Probes live Alpaca Market Data feed entitlements (SIP equities + OPRA options)."""
    key = (api_key or "").strip()
    secret = (api_secret or "").strip()
    if not key or not secret:
        return {
            "configured": False,
            "algo_trader_plus_active": False,
            "stocks_feed": None,
            "options_feed": None,
            "sip_enabled": False,
            "opra_enabled": False,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    cache_key = key[:12]
    now_mono = time.monotonic()
    if not force_refresh and cache_key in _ENTITLEMENT_CACHE:
        ts_c, cached = _ENTITLEMENT_CACHE[cache_key]
        if (now_mono - ts_c) < _ENTITLEMENT_TTL_SEC:
            return dict(cached)

    hdrs = _headers(key, secret)
    sip_enabled = False
    opra_enabled = False
    sip_error: str | None = None
    opra_error: str | None = None
    spy_snap: dict[str, Any] = {}

    own_client = client is None
    cli = client or httpx.Client(timeout=10.0)
    try:
        # 1. Probe SIP equities
        r_sip = cli.get(
            f"{ALPACA_DATA_BASE}/v2/stocks/snapshots",
            headers=hdrs,
            params={"symbols": "SPY", "feed": "sip"},
        )
        if r_sip.status_code == 200:
            sip_enabled = True
            spy_snap = (r_sip.json() or {}).get("SPY") or {}
        else:
            sip_error = _extract_error_msg(r_sip)
            r_iex = cli.get(
                f"{ALPACA_DATA_BASE}/v2/stocks/snapshots",
                headers=hdrs,
                params={"symbols": "SPY", "feed": "iex"},
            )
            if r_iex.status_code == 200:
                spy_snap = (r_iex.json() or {}).get("SPY") or {}

        # 2. Probe OPRA options
        r_opra = cli.get(
            f"{ALPACA_DATA_BASE}/v1beta1/options/snapshots/SPY",
            headers=hdrs,
            params={"feed": "opra", "limit": 1},
        )
        if r_opra.status_code == 200:
            opra_enabled = True
        else:
            opra_error = _extract_error_msg(r_opra)
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca market data entitlement probe error: %s", exc)
        sip_error = sip_error or str(exc)[:160]
    finally:
        if own_client:
            cli.close()

    parsed_spy = parse_equity_snapshot("SPY", spy_snap, feed="sip" if sip_enabled else "iex") if spy_snap else {}
    res = {
        "configured": True,
        "algo_trader_plus_active": bool(sip_enabled and opra_enabled),
        "sip_enabled": sip_enabled,
        "opra_enabled": opra_enabled,
        "stocks_feed": "sip" if sip_enabled else "iex",
        "options_feed": "opra" if opra_enabled else "indicative",
        "sip_error": sip_error,
        "opra_error": opra_error,
        "needs_opra_agreement": bool(opra_error and "agreement" in opra_error.lower()),
        "spy_bid": parsed_spy.get("bid"),
        "spy_ask": parsed_spy.get("ask"),
        "spy_mid": parsed_spy.get("mid"),
        "spy_last": parsed_spy.get("last"),
        "spy_mark": parsed_spy.get("mark_px"),
        "spy_quote_ts": parsed_spy.get("quote_ts"),
        "market_open_window": is_us_market_open_window(),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    _ENTITLEMENT_CACHE[cache_key] = (now_mono, dict(res))
    return res


def parse_equity_snapshot(ticker: str, snap: Mapping[str, Any], *, feed: str) -> dict[str, Any]:
    """Parses one Alpaca `/v2/stocks/snapshots` payload into a normalized real-time quote dict."""
    q = snap.get("latestQuote") or {}
    t = snap.get("latestTrade") or {}
    dbar = snap.get("dailyBar") or {}
    pbar = snap.get("prevDailyBar") or {}

    bid = _safe_float(q.get("bp"))
    ask = _safe_float(q.get("ap"))
    last = _safe_float(t.get("p"))
    day_open = _safe_float(dbar.get("o"))
    day_high = _safe_float(dbar.get("h"))
    day_low = _safe_float(dbar.get("l"))
    day_close = _safe_float(dbar.get("c"))
    day_vwap = _safe_float(dbar.get("vw"))
    day_vol_raw = dbar.get("v")
    day_volume = int(float(day_vol_raw)) if day_vol_raw is not None else 0
    prev_close = _safe_float(pbar.get("c"))

    mid: float | None = None
    spread_bps: float | None = None
    quote_usable = False
    if bid and ask and bid > 0 and ask >= bid:
        mid = round((bid + ask) / 2.0, 4)
        if mid > 0:
            spread_bps = round(((ask - bid) / mid) * 10000.0, 1)
            # Guard against wide/stale IEX-only or after-hours dummy spreads (>5% wide)
            quote_usable = (ask - bid) / mid <= 0.05

    # Prefer tight NBBO midpoint during live hours; fall back cleanly to last trade / daily close
    mark_px = mid if quote_usable else (last or day_close or mid)
    day_chg_pct: float | None = None
    if mark_px and prev_close and prev_close > 0:
        day_chg_pct = round(((mark_px / prev_close) - 1.0) * 100.0, 2)

    return {
        "ticker": ticker.upper(),
        "feed": feed,
        "bid": round(bid, 4) if bid and bid > 0 else None,
        "ask": round(ask, 4) if ask and ask > 0 else None,
        "mid": mid,
        "last": round(last, 4) if last and last > 0 else None,
        "mark_px": round(mark_px, 4) if mark_px and mark_px > 0 else None,
        "day_open": round(day_open, 4) if day_open and day_open > 0 else None,
        "day_high": round(day_high, 4) if day_high and day_high > 0 else None,
        "day_low": round(day_low, 4) if day_low and day_low > 0 else None,
        "day_volume": max(0, day_volume),
        "day_vwap": round(day_vwap, 4) if day_vwap and day_vwap > 0 else None,
        "prev_close": round(prev_close, 4) if prev_close and prev_close > 0 else None,
        "day_chg_pct": day_chg_pct,
        "spread_bps": spread_bps,
        "quote_usable": quote_usable,
        "quote_ts": q.get("t") or t.get("t"),
        "trade_ts": t.get("t"),
    }


_OCC_RE = re.compile(r"^([A-Z0-9]+?)(\d{6})([CP])(\d{8})$")


def parse_occ_symbol_details(occ_symbol: str) -> tuple[str, str, float] | None:
    """Parses OCC option symbol (e.g. `NVDA270122C00120000`) -> `(expiry_iso, right, strike)`."""
    m = _OCC_RE.match(str(occ_symbol or "").strip().upper())
    if not m:
        return None
    _root, yymmdd, right, strike_raw = m.groups()
    try:
        yr = 2000 + int(yymmdd[:2])
        mo = int(yymmdd[2:4])
        dy = int(yymmdd[4:6])
        exp = date(yr, mo, dy).isoformat()
        strike = round(int(strike_raw) / 1000.0, 4)
        if strike <= 0:
            return None
        return exp, right, strike
    except Exception:  # noqa: BLE001
        return None


def parse_option_snapshot(occ_symbol: str, snap: Mapping[str, Any], *, feed: str) -> dict[str, Any]:
    """Parses one Alpaca `/v1beta1/options/snapshots` payload into normalized live option quote + Greeks."""
    q = snap.get("latestQuote") or {}
    t = snap.get("latestTrade") or {}
    g = snap.get("greeks") or {}
    dbar = snap.get("dailyBar") or {}

    bid = _safe_float(q.get("bp"))
    ask = _safe_float(q.get("ap"))
    last = _safe_float(t.get("p")) or _safe_float(dbar.get("c"))
    mid: float | None = None
    if bid is not None and ask is not None and ask > 0 and bid >= 0:
        mid = round((bid + ask) / 2.0, 4)
    elif last is not None and last > 0:
        mid = round(last, 4)

    return {
        "occ_symbol": occ_symbol.upper(),
        "feed": feed,
        "bid": round(bid, 4) if bid is not None and bid >= 0 else None,
        "ask": round(ask, 4) if ask is not None and ask > 0 else None,
        "mid": mid,
        "last": round(last, 4) if last is not None and last > 0 else None,
        "iv": _safe_float(snap.get("impliedVolatility")),
        "delta": _safe_float(g.get("delta")),
        "gamma": _safe_float(g.get("gamma")),
        "theta": _safe_float(g.get("theta")),
        "vega": _safe_float(g.get("vega")),
        "quote_ts": q.get("t") or t.get("t"),
    }


def fetch_live_equity_quotes(
    api_key: str,
    api_secret: str,
    tickers: Sequence[str],
    *,
    prefer_sip: bool = True,
    client: httpx.Client | None = None,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Batch-fetches live equity snapshots (SIP with automatic IEX fallback).

    Returns `(quotes_by_ticker, feed_used)`.
    """
    clean = sorted({str(t or "").strip().upper() for t in tickers if str(t or "").strip()})
    if not clean or not (api_key or "").strip() or not (api_secret or "").strip():
        return {}, "none"

    # Alpaca expects dot-separated share classes (BRK.B, BF.B) rather than hyphens (BRK-B, BF-B)
    alp_to_canon: dict[str, str] = {}
    alp_symbols: list[str] = []
    for sym in clean:
        alp_sym = sym.replace("-", ".")
        alp_to_canon[alp_sym] = sym
        alp_symbols.append(alp_sym)

    hdrs = _headers(api_key, api_secret)
    feed = "sip" if prefer_sip else "iex"
    out: dict[str, dict[str, Any]] = {}

    own_client = client is None
    cli = client or httpx.Client(timeout=12.0)
    try:
        for i in range(0, len(alp_symbols), 50):
            batch = alp_symbols[i : i + 50]
            r = cli.get(
                f"{ALPACA_DATA_BASE}/v2/stocks/snapshots",
                headers=hdrs,
                params={"symbols": ",".join(batch), "feed": feed},
            )
            if r.status_code in (401, 403) and feed == "sip":
                log.info("Alpaca SIP returned %s; falling back to IEX feed", r.status_code)
                feed = "iex"
                r = cli.get(
                    f"{ALPACA_DATA_BASE}/v2/stocks/snapshots",
                    headers=hdrs,
                    params={"symbols": ",".join(batch), "feed": feed},
                )
            if r.status_code != 200:
                log.warning("Alpaca equity snapshots HTTP %s: %s", r.status_code, r.text[:200])
                continue
            payload = r.json() or {}
            if isinstance(payload, dict):
                for sym, snap in payload.items():
                    if isinstance(snap, dict):
                        canon = alp_to_canon.get(sym.upper(), sym.upper())
                        out[canon] = parse_equity_snapshot(canon, snap, feed=feed)
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca live equity quote batch failed: %s", exc)
    finally:
        if own_client:
            cli.close()
    return out, feed


def fetch_live_option_quotes(
    api_key: str,
    api_secret: str,
    occ_symbols: Sequence[str],
    *,
    prefer_opra: bool = True,
    client: httpx.Client | None = None,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Batch-fetches live option contract snapshots (OPRA with automatic indicative fallback).

    Returns `(quotes_by_occ_symbol, feed_used)`.
    """
    clean = sorted({str(s or "").strip().upper() for s in occ_symbols if str(s or "").strip()})
    if not clean or not (api_key or "").strip() or not (api_secret or "").strip():
        return {}, "none"

    hdrs = _headers(api_key, api_secret)
    feed = "opra" if prefer_opra else "indicative"
    out: dict[str, dict[str, Any]] = {}

    own_client = client is None
    cli = client or httpx.Client(timeout=12.0)
    try:
        for i in range(0, len(clean), 50):
            batch = clean[i : i + 50]
            r = cli.get(
                f"{ALPACA_DATA_BASE}/v1beta1/options/snapshots",
                headers=hdrs,
                params={"symbols": ",".join(batch), "feed": feed},
            )
            if r.status_code in (401, 403) and feed == "opra":
                log.info("Alpaca OPRA returned %s; falling back to indicative feed", r.status_code)
                feed = "indicative"
                r = cli.get(
                    f"{ALPACA_DATA_BASE}/v1beta1/options/snapshots",
                    headers=hdrs,
                    params={"symbols": ",".join(batch), "feed": feed},
                )
            if r.status_code != 200:
                log.warning("Alpaca option snapshots HTTP %s: %s", r.status_code, r.text[:200])
                continue
            payload = r.json() or {}
            snaps = payload.get("snapshots") if isinstance(payload, dict) else None
            if isinstance(snaps, dict):
                for occ, snap in snaps.items():
                    if isinstance(snap, dict):
                        out[occ.upper()] = parse_option_snapshot(occ, snap, feed=feed)
    except Exception as exc:  # noqa: BLE001
        log.warning("Alpaca live option quote batch failed: %s", exc)
    finally:
        if own_client:
            cli.close()
    return out, feed


def price_live_vertical_spread(
    api_key: str,
    api_secret: str,
    ticker: str,
    legs: Sequence[Mapping[str, Any]],
    *,
    prefer_opra: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any] | None:
    """Computes live OPRA (or indicative) NBBO midpoint, natural debit & liquidation value for a 2-leg vertical spread."""
    if not legs or len(legs) != 2:
        return None
    buy_leg = next((l for l in legs if str(l.get("side") or "").upper() == "BUY"), None)
    sell_leg = next((l for l in legs if str(l.get("side") or "").upper() == "SELL"), None)
    if not buy_leg or not sell_leg:
        return None

    try:
        buy_occ = format_occ_option_symbol(
            ticker, str(buy_leg.get("expiry") or ""), str(buy_leg.get("right") or ""), float(buy_leg.get("strike") or 0.0)
        )
        sell_occ = format_occ_option_symbol(
            ticker, str(sell_leg.get("expiry") or ""), str(sell_leg.get("right") or ""), float(sell_leg.get("strike") or 0.0)
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("Could not format OCC symbols for %s spread: %s", ticker, exc)
        return None

    quotes, feed = fetch_live_option_quotes(
        api_key,
        api_secret,
        [buy_occ, sell_occ],
        prefer_opra=prefer_opra,
        client=client,
    )
    bq = quotes.get(buy_occ)
    sq = quotes.get(sell_occ)
    if not bq or not sq:
        return None

    b_bid = bq.get("bid")
    b_ask = bq.get("ask")
    b_mid = bq.get("mid")
    s_bid = sq.get("bid")
    s_ask = sq.get("ask")
    s_mid = sq.get("mid")

    if b_mid is None or s_mid is None:
        return None

    width = abs(float(buy_leg.get("strike") or 0.0) - float(sell_leg.get("strike") or 0.0))
    mid_debit = round(max(0.01, b_mid - s_mid), 2)
    natural_debit = (
        round(max(0.01, b_ask - (s_bid or 0.0)), 2)
        if (b_ask is not None and s_bid is not None)
        else mid_debit
    )
    liq_value = (
        round(max(0.0, (b_bid or 0.0) - s_ask), 2)
        if (b_bid is not None and s_ask is not None and s_ask > 0)
        else round(max(0.0, b_mid - s_mid), 2)
    )
    if width > 0:
        mid_debit = min(mid_debit, round(width, 2))
        natural_debit = min(natural_debit, round(width, 2))
        liq_value = min(liq_value, round(width, 2))

    slippage_pct = (
        round(((natural_debit - mid_debit) / mid_debit) * 100.0, 1)
        if mid_debit > 0 and natural_debit >= mid_debit
        else 0.0
    )

    return {
        "ticker": ticker.upper(),
        "feed": feed,
        "buy_occ": buy_occ,
        "sell_occ": sell_occ,
        "buy_leg": bq,
        "sell_leg": sq,
        "mid_debit": mid_debit,
        "natural_debit": natural_debit,
        "liq_value": liq_value,
        "spread_width": round(width, 2),
        "max_profit_at_mid": round(max(0.0, width - mid_debit), 2) if width > 0 else None,
        "bid_ask_slippage_pct": slippage_pct,
        "quote_ts": bq.get("quote_ts") or sq.get("quote_ts"),
    }


def resolve_platform_market_data_credentials(
    settings: Settings,
    fallback_key: str = "",
    fallback_secret: str = "",
) -> tuple[str, str]:
    """Resolves the shared platform-wide Alpaca Market Data feed credentials.

    ALWAYS prefers the platform's Algo Trader Plus (`SIP` + `OPRA`) server
    credentials (`settings.alpaca_api_key` / `settings.alpaca_api_secret`) so
    every invited member (e.g. Harry) automatically benefits from real-time
    consolidated quotes while keeping their own isolated Alpaca Paper keys
    strictly for personal trade execution.
    """
    pk = (settings.alpaca_api_key or "").strip()
    ps = (settings.alpaca_api_secret or "").strip()
    if pk and ps:
        return pk, ps
    fk = (fallback_key or "").strip()
    fs = (fallback_secret or "").strip()
    if fk and fs:
        return fk, fs
    return "", ""


def _resolve_market_data_credentials(
    db: Database,
    settings: Settings,
    user_handle: str = "bud",
) -> tuple[str, str]:
    """Resolves the active Alpaca API key/secret for market data calls (platform env first, then vault)."""
    pk, ps = resolve_platform_market_data_credentials(settings)
    if pk and ps:
        return pk, ps
    router = AlpacaAccountRouter.for_user(settings, db, user_handle=user_handle)
    for bridge in (router.bridge_for_manual(), router.bridge_for_all_models(), router.bridge_for_model("high_alpha_options")):
        if bridge and bridge.is_configured:
            return bridge._key, bridge._secret  # noqa: SLF001
    return "", ""


def _clamp_num(val: float | None, limit: float) -> float | None:
    if val is None:
        return None
    f = float(val)
    if f != f:  # NaN
        return None
    return max(-limit, min(limit, f))


def sync_universe_live_sip_bars(
    db: Database,
    settings: Settings,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Refreshes today's live SIP intraday OHLCV/VWAP bar across ALL ~740 active US equities in `market_bars_1m`.

    Uses 50-symbol batched Alpaca `SIP` snapshots (~15 HTTP calls, < 2s total) and upserts a
    single clean row per ticker for today's US Eastern trading date (`YYYY-MM-DD 00:00:00+00`)
    so every table, chart, watchlist, Trade Lab gauge, and MCP tool shows live intraday prices
    with zero table bloat.
    """
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ET_TZ)
    if not force and not is_us_market_open_window(now_utc):
        return {"skipped": True, "reason": "outside_us_market_hours"}

    api_key, api_secret = resolve_platform_market_data_credentials(settings)
    if not api_key or not api_secret:
        return {"skipped": True, "reason": "alpaca_not_configured"}

    # Determine today's US Eastern trading date bucket (matches market_bars_1m daily convention)
    bar_date = now_et.date()
    bar_ts_iso = f"{bar_date.isoformat()}T00:00:00+00:00"

    with db.connection() as conn:
        eq_rows = conn.execute(
            """
            SELECT id, ticker
            FROM companies
            WHERE is_active = TRUE
              AND COALESCE(sector, '') <> 'Crypto'
              AND ticker ~ '^[A-Z]{1,5}([.-][A-Z])?$'
            ORDER BY COALESCE(adv_usd_20d, 0) DESC, ticker ASC
            """
        ).fetchall()

    cid_by_tkr = {str(r["ticker"]).upper(): int(r["id"]) for r in eq_rows}
    if not cid_by_tkr:
        return {"skipped": False, "tickers_total": 0, "bars_upserted": 0}

    quotes, feed = fetch_live_equity_quotes(api_key, api_secret, list(cid_by_tkr.keys()), prefer_sip=True)
    upsert_rows: list[tuple[Any, ...]] = []
    for tkr, q in quotes.items():
        cid = cid_by_tkr.get(tkr)
        mark = q.get("mark_px")
        if not cid or not mark or mark <= 0:
            continue
        op = q.get("day_open") or mark
        hi = max(float(q.get("day_high") or mark), float(mark), float(op))
        lo = min(float(q.get("day_low") or mark), float(mark), float(op))
        vol = int(q.get("day_volume") or 0)
        vwap = q.get("day_vwap")
        upsert_rows.append((bar_ts_iso, cid, round(float(op), 4), round(hi, 4), round(lo, 4), round(float(mark), 4), vol, vwap))

    if upsert_rows:
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO market_bars_1m (ts, company_id, open, high, low, close, volume, vwap)
                    VALUES (%s::timestamptz, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, ts) DO UPDATE SET
                        open = EXCLUDED.open,
                        high = GREATEST(market_bars_1m.high, EXCLUDED.high),
                        low = LEAST(market_bars_1m.low, EXCLUDED.low),
                        close = EXCLUDED.close,
                        volume = GREATEST(market_bars_1m.volume, EXCLUDED.volume),
                        vwap = COALESCE(EXCLUDED.vwap, market_bars_1m.vwap)
                    """,
                    upsert_rows,
                )
            conn.commit()

    return {
        "skipped": False,
        "feed": feed,
        "bar_date": bar_date.isoformat(),
        "tickers_total": len(cid_by_tkr),
        "bars_upserted": len(upsert_rows),
        "synced_at": now_utc.isoformat(),
    }


def sync_active_opra_options_chains(
    db: Database,
    settings: Settings,
    *,
    max_tickers: int = 40,
    force: bool = False,
) -> dict[str, Any]:
    """Refreshes live OPRA options chains (7-75 DTE, +/-25% of spot) for active approvals, watchlists & open spreads."""
    now_utc = datetime.now(timezone.utc)
    if not force and not is_us_market_open_window(now_utc):
        return {"skipped": True, "reason": "outside_us_market_hours"}

    api_key, api_secret = resolve_platform_market_data_credentials(settings)
    if not api_key or not api_secret:
        return {"skipped": True, "reason": "alpaca_not_configured"}

    with db.connection() as conn:
        active_rows = conn.execute(
            """
            WITH priority_cids AS (
                SELECT company_id, 0 AS prio FROM user_trades
                WHERE status = 'open' AND structure_kind NOT IN ('equity_long', 'equity_short')
                UNION ALL
                SELECT company_id, 1 AS prio FROM trade_approvals WHERE decision = 'pending'
                UNION ALL
                SELECT company_id, 2 AS prio FROM model_portfolio_positions
                WHERE status = 'open' AND structure_kind IN ('call_spread', 'put_spread', 'collar', 'iron_condor', 'calendar_spread', 'long_straddle')
                UNION ALL
                SELECT company_id, 3 AS prio FROM user_watchlist_items
            ),
            dedup AS (
                SELECT company_id, MIN(prio) AS prio FROM priority_cids GROUP BY company_id
            ),
            latest_px AS (
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS spot
                FROM market_bars_1m
                ORDER BY company_id, ts DESC
            )
            SELECT c.id, c.ticker, lp.spot
            FROM dedup d
            JOIN companies c ON c.id = d.company_id
            LEFT JOIN latest_px lp ON lp.company_id = c.id
            WHERE c.is_active = TRUE
              AND COALESCE(c.sector, '') <> 'Crypto'
              AND c.ticker ~ '^[A-Z]{1,5}$'
            ORDER BY d.prio ASC, COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (int(max_tickers),),
        ).fetchall()

    if not active_rows:
        return {"skipped": False, "tickers_synced": 0, "contracts_saved": 0}

    today_et = now_utc.astimezone(ET_TZ).date()
    exp_gte = (today_et + timedelta(days=7)).isoformat()
    exp_lte = (today_et + timedelta(days=75)).isoformat()
    snap_ts = now_utc.replace(second=0, microsecond=0).isoformat()
    hdrs = _headers(api_key, api_secret)

    # Preload latest known open_interest by contract_symbol so live OPRA ticks keep real OI
    cids = [int(r["id"]) for r in active_rows]
    oi_map: dict[str, int] = {}
    with db.connection() as conn:
        for orow in conn.execute(
            """
            SELECT DISTINCT ON (contract_symbol) contract_symbol, open_interest
            FROM options_chain_snapshots
            WHERE company_id = ANY(%s) AND ts >= now() - INTERVAL '5 days' AND open_interest IS NOT NULL
            ORDER BY contract_symbol, ts DESC
            """,
            (cids,),
        ).fetchall():
            oi_map[str(orow["contract_symbol"]).upper()] = int(orow["open_interest"])

    feed = "opra"
    tickers_ok = 0
    contracts_saved = 0
    errors = 0

    with httpx.Client(headers=hdrs, timeout=15.0) as cli:
        for row in active_rows:
            cid = int(row["id"])
            tkr = str(row["ticker"]).upper()
            spot = float(row["spot"] or 0.0)
            params: dict[str, Any] = {
                "feed": feed,
                "limit": 200,
                "expiration_date_gte": exp_gte,
                "expiration_date_lte": exp_lte,
            }
            if spot > 1.0:
                params["strike_price_gte"] = str(round(spot * 0.75, 2))
                params["strike_price_lte"] = str(round(spot * 1.25, 2))
            try:
                resp = cli.get(f"{ALPACA_DATA_BASE}/v1beta1/options/snapshots/{tkr}", params=params)
                if resp.status_code in (401, 403) and feed == "opra":
                    feed = "indicative"
                    params["feed"] = feed
                    resp = cli.get(f"{ALPACA_DATA_BASE}/v1beta1/options/snapshots/{tkr}", params=params)
                if resp.status_code != 200:
                    errors += 1
                    continue
                snaps = (resp.json() or {}).get("snapshots") or {}
                if not isinstance(snaps, dict) or not snaps:
                    continue
                insert_rows: list[tuple[Any, ...]] = []
                for occ, raw in snaps.items():
                    if not isinstance(raw, dict):
                        continue
                    parsed_occ = parse_occ_symbol_details(occ)
                    if not parsed_occ:
                        continue
                    exp_iso, right_ch, strike_val = parsed_occ
                    pq = parse_option_snapshot(occ, raw, feed=feed)
                    dbar = raw.get("dailyBar") or {}
                    vol = int(float(dbar.get("v") or 0))
                    oi = oi_map.get(occ.upper())
                    insert_rows.append(
                        (
                            snap_ts,
                            cid,
                            occ.upper(),
                            exp_iso,
                            strike_val,
                            right_ch,
                            pq.get("bid"),
                            pq.get("ask"),
                            pq.get("last"),
                            vol,
                            oi,
                            _clamp_num(pq.get("iv"), 99.0),
                            _clamp_num(pq.get("delta"), 9.9),
                            _clamp_num(pq.get("gamma"), 9.9),
                            _clamp_num(pq.get("theta"), 99.0),
                            _clamp_num(pq.get("vega"), 99.0),
                            round(spot, 4) if spot > 0 else None,
                        )
                    )
                if insert_rows:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO options_chain_snapshots (
                                    ts, company_id, contract_symbol, expiry_date, strike, option_right,
                                    bid, ask, last_price, volume, open_interest,
                                    iv, delta, gamma, theta, vega, underlying_px
                                ) VALUES (
                                    %s::timestamptz, %s, %s, %s::date, %s, %s,
                                    %s, %s, %s, %s, %s,
                                    %s, %s, %s, %s, %s, %s
                                )
                                ON CONFLICT (company_id, ts, contract_symbol) DO UPDATE SET
                                    bid = EXCLUDED.bid,
                                    ask = EXCLUDED.ask,
                                    last_price = EXCLUDED.last_price,
                                    volume = EXCLUDED.volume,
                                    open_interest = COALESCE(EXCLUDED.open_interest, options_chain_snapshots.open_interest),
                                    iv = COALESCE(EXCLUDED.iv, options_chain_snapshots.iv),
                                    delta = COALESCE(EXCLUDED.delta, options_chain_snapshots.delta),
                                    gamma = COALESCE(EXCLUDED.gamma, options_chain_snapshots.gamma),
                                    theta = COALESCE(EXCLUDED.theta, options_chain_snapshots.theta),
                                    vega = COALESCE(EXCLUDED.vega, options_chain_snapshots.vega),
                                    underlying_px = COALESCE(EXCLUDED.underlying_px, options_chain_snapshots.underlying_px)
                                """,
                                insert_rows,
                            )
                        conn.commit()
                    tickers_ok += 1
                    contracts_saved += len(insert_rows)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.debug("Live OPRA chain sync skip %s: %s", tkr, exc)

    return {
        "skipped": False,
        "feed": feed,
        "tickers_targeted": len(active_rows),
        "tickers_synced": tickers_ok,
        "contracts_saved": contracts_saved,
        "errors": errors,
        "synced_at": now_utc.isoformat(),
    }


def sync_live_marks_and_monitor(
    db: Database,
    settings: Settings,
    *,
    user_handle: str = "bud",
    execute_exits: bool = True,
    force: bool = False,
    sync_universe_bars: bool = True,
    sync_active_options: bool | None = None,
) -> dict[str, Any]:
    """Intraday real-time price sync, mark-to-market & automated stop-loss / profit-target monitor.

    Runs every 5 minutes during US market hours (09:30-16:05 ET):
      1. Refreshes today's live SIP OHLCV/VWAP bar across ALL ~740 US equities in `market_bars_1m` (<2s).
      2. Every 15 minutes (or when `sync_active_options=True`), refreshes live OPRA option chains
         for active trade approvals, open spreads & watchlists.
      3. Marks every open model portfolio position live on SIP + OPRA and triggers intraday stops/targets.
    """
    now_utc = datetime.now(timezone.utc)
    if not force and not is_us_market_open_window(now_utc):
        return {"skipped": True, "reason": "outside_us_market_hours"}

    universe_sync: dict[str, Any] | None = None
    if sync_universe_bars:
        try:
            universe_sync = sync_universe_live_sip_bars(db, settings, force=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("Universe live SIP bar sync warning: %s", exc)
            universe_sync = {"error": str(exc)[:180]}

    options_sync: dict[str, Any] | None = None
    should_sync_opts = sync_active_options if sync_active_options is not None else (now_utc.minute % 15 < 5)
    if should_sync_opts:
        try:
            options_sync = sync_active_opra_options_chains(db, settings, max_tickers=60, force=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("Active OPRA options chain sync warning: %s", exc)
            options_sync = {"error": str(exc)[:180]}

    api_key, api_secret = _resolve_market_data_credentials(db, settings, user_handle=user_handle)
    if not api_key or not api_secret:
        return {"skipped": True, "reason": "alpaca_not_configured"}

    with db.connection() as conn:
        open_positions = conn.execute(
            """
            SELECT p.id, p.portfolio_id, p.company_id, p.ticker, p.direction,
                   p.structure_kind, p.structure_spec, p.entry_px::float8 AS entry_px,
                   p.mark_px::float8 AS mark_px, p.allocated_usd::float8 AS allocated_usd,
                   p.opened_at,
                   c.sector,
                   mp.code AS portfolio_code,
                   mp.stop_loss_pct::float8 AS stop_loss_pct,
                   mp.take_profit_pct::float8 AS take_profit_pct,
                   mp.max_hold_days
            FROM model_portfolio_positions p
            JOIN model_portfolios mp ON mp.id = p.portfolio_id
            JOIN companies c ON c.id = p.company_id
            WHERE p.status = 'open' AND mp.is_active
            ORDER BY mp.code, p.id
            """
        ).fetchall()

    if not open_positions:
        return {"skipped": False, "open_positions": 0, "marked": 0, "exits_triggered": 0, "exits": []}

    eq_tickers: set[str] = set()
    occ_symbols: set[str] = set()
    multi_leg_kinds = ("call_spread", "put_spread", "iron_condor", "calendar_spread", "long_straddle")
    # Maps position_id -> (list of (occ_symbol, side_upper), min_dte)
    opt_leg_map: dict[int, tuple[list[tuple[str, str]], int | None]] = {}
    today = date.today()

    for pos in open_positions:
        sk = str(pos["structure_kind"] or "")
        tkr = str(pos["ticker"] or "").upper()
        if str(pos["sector"] or "") == "Crypto":
            continue
        eq_tickers.add(tkr)
        if sk in multi_leg_kinds:
            spec = pos["structure_spec"] or {}
            legs = spec.get("legs") or []
            if len(legs) >= 2:
                parsed_legs: list[tuple[str, str]] = []
                dtes: list[int] = []
                ok_legs = True
                for leg in legs:
                    try:
                        side_u = str(leg.get("side") or "").upper()
                        occ = format_occ_option_symbol(
                            tkr,
                            str(leg.get("expiry") or ""),
                            str(leg.get("right") or ""),
                            float(leg.get("strike") or 0.0),
                        )
                        parsed_legs.append((occ, side_u))
                        dtes.append((date.fromisoformat(str(leg.get("expiry") or "")[:10]) - today).days)
                    except Exception:  # noqa: BLE001
                        ok_legs = False
                        break
                if ok_legs and parsed_legs:
                    for occ, _ in parsed_legs:
                        occ_symbols.add(occ)
                    opt_leg_map[int(pos["id"])] = (parsed_legs, min(dtes) if dtes else None)

    with httpx.Client(timeout=12.0) as cli:
        eq_quotes, eq_feed = fetch_live_equity_quotes(api_key, api_secret, sorted(eq_tickers), prefer_sip=True, client=cli)
        opt_quotes, opt_feed = fetch_live_option_quotes(api_key, api_secret, sorted(occ_symbols), prefer_opra=True, client=cli)

    router = AlpacaAccountRouter.for_user(settings, db, user_handle=user_handle) if execute_exits else None
    marked = 0
    exits: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc)

    with db.connection() as conn:
        for pos in open_positions:
            pid = int(pos["id"])
            sk = str(pos["structure_kind"] or "")
            tkr = str(pos["ticker"] or "").upper()
            entry_px = float(pos["entry_px"] or 0.0)
            allocated = float(pos["allocated_usd"] or 0.0)
            stop_loss_pct = float(pos["stop_loss_pct"] or 8.0)
            take_profit_pct = float(pos["take_profit_pct"] or 20.0)
            if entry_px <= 0 or allocated <= 0:
                continue

            spot_live = (eq_quotes.get(tkr) or {}).get("mark_px")
            spread_val: float | None = None
            min_dte: int | None = None
            mark_source = f"alpaca_{eq_feed}"

            if sk in multi_leg_kinds:
                if pid not in opt_leg_map:
                    continue
                leg_pairs, min_dte = opt_leg_map[pid]
                if sk in ("call_spread", "put_spread") and len(leg_pairs) == 2:
                    b_occ = next((o for o, s in leg_pairs if s == "BUY"), leg_pairs[0][0])
                    s_occ = next((o for o, s in leg_pairs if s == "SELL"), leg_pairs[1][0])
                    bq = opt_quotes.get(b_occ)
                    sq = opt_quotes.get(s_occ)
                    if not bq or not sq:
                        continue
                    b_bid = bq.get("bid")
                    s_ask = sq.get("ask")
                    b_mid = bq.get("mid")
                    s_mid = sq.get("mid")
                    if b_bid is not None and s_ask is not None and s_ask > 0 and b_bid > 0:
                        spread_val = round(max(0.0, b_bid - s_ask), 2)
                    elif b_mid is not None and s_mid is not None:
                        spread_val = round(max(0.0, b_mid - s_mid), 2)
                    else:
                        continue
                else:
                    # Composite mid marking for 2-leg/4-leg vol structures (iron_condor, calendar_spread, long_straddle)
                    net_val = 0.0
                    all_ok = True
                    for occ, side_u in leg_pairs:
                        q = opt_quotes.get(occ)
                        mid = q.get("mid") if q else None
                        if mid is None or mid < 0:
                            all_ok = False
                            break
                        if sk == "iron_condor":
                            # Cost-to-close: buy back SELL legs (+mid), sell back BUY wings (-mid)
                            net_val += float(mid) if side_u == "SELL" else -float(mid)
                        else:
                            # Debit liquidation value: sell BUY legs (+mid), buy back SELL legs (-mid)
                            net_val += float(mid) if side_u == "BUY" else -float(mid)
                    if not all_ok:
                        continue
                    spread_val = round(max(0.0, net_val), 2)
                mark_source = f"alpaca_{opt_feed}"
                live_px = float(spot_live or pos["mark_px"] or entry_px)
            else:
                if spot_live is None or spot_live <= 0:
                    continue
                live_px = float(spot_live)

            spec = pos["structure_spec"] or {}
            ret_pct, pnl_usd, r_mult = compute_position_pnl(
                entry_px=entry_px,
                mark_px=live_px,
                direction=str(pos["direction"] or "bullish"),
                structure_kind=sk,
                structure_spec=spec,
                allocated_usd=allocated,
                stop_loss_pct=stop_loss_pct,
                spread_mark_value=spread_val,
            )
            marked += 1

            spread_max_ret_pct: float | None = None
            if sk == "iron_condor" and spec.get("net_credit") and spec.get("max_risk_per_share"):
                cred = float(spec["net_credit"])
                mr = float(spec["max_risk_per_share"])
                if cred > 0 and mr > 0:
                    spread_max_ret_pct = (cred / mr) * 100.0
            elif sk in ("call_spread", "put_spread") and spec.get("net_debit") and spec.get("width"):
                deb = float(spec["net_debit"])
                wid = float(spec["width"])
                if deb > 0 and wid > deb:
                    spread_max_ret_pct = ((wid - deb) / deb) * 100.0

            days_held = max(0.0, (now_utc - pos["opened_at"]).total_seconds() / 86400.0) if pos.get("opened_at") else 0.0
            exit_reason = evaluate_exit_trigger(
                entry_px=entry_px,
                mark_px=live_px,
                direction=str(pos["direction"] or "bullish"),
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
                days_held=days_held,
                max_hold_days=int(pos["max_hold_days"] or 45),
                auto_exit_on_reversal=False,
                current_consensus_score=None,
                structure_kind=sk,
                spread_ret_pct=ret_pct if sk in multi_leg_kinds else None,
                spread_max_ret_pct=spread_max_ret_pct,
                min_leg_dte=min_dte,
            )

            if execute_exits and exit_reason:
                conn.execute(
                    """
                    UPDATE model_portfolio_positions
                    SET mark_px = %s,
                        unrealized_pct = %s,
                        unrealized_usd = %s,
                        exit_px = %s,
                        realized_pct = %s,
                        realized_usd = %s,
                        r_multiple = %s,
                        mark_source = %s,
                        stale_mark = FALSE,
                        status = 'closed',
                        exit_reason = %s,
                        closed_at = now(),
                        updated_at = now()
                    WHERE id = %s AND status = 'open'
                    """,
                    (
                        live_px,
                        ret_pct,
                        pnl_usd,
                        spread_val if spread_val is not None else live_px,
                        ret_pct,
                        pnl_usd,
                        r_mult,
                        mark_source,
                        f"intraday_{exit_reason}",
                        pid,
                    ),
                )
                broker_res: dict[str, Any] = {"mirrored": False}
                if router is not None:
                    bridge = router.bridge_for_model(str(pos["portfolio_code"])) or router.bridge_for_all_models()
                    if bridge and bridge.is_configured:
                        broker_res = bridge.close_position_or_spread(
                            ticker=tkr,
                            structure_kind=sk,
                            legs=spec.get("legs") or [],
                            is_crypto=False,
                            db=db,
                            company_id=int(pos["company_id"]),
                            source_id=f"{pos['portfolio_code']}_{pid}",
                            exit_reason=f"intraday_{exit_reason}",
                            created_by="intraday_monitor",
                        )
                exits.append(
                    {
                        "position_id": pid,
                        "portfolio_code": pos["portfolio_code"],
                        "ticker": tkr,
                        "structure_kind": sk,
                        "exit_reason": f"intraday_{exit_reason}",
                        "exit_px": spread_val if spread_val is not None else live_px,
                        "pnl_usd": pnl_usd,
                        "pnl_pct": ret_pct,
                        "mark_source": mark_source,
                        "broker": broker_res,
                    }
                )
            else:
                conn.execute(
                    """
                    UPDATE model_portfolio_positions
                    SET mark_px = %s,
                        unrealized_pct = %s,
                        unrealized_usd = %s,
                        r_multiple = %s,
                        mark_source = %s,
                        stale_mark = FALSE,
                        updated_at = now()
                    WHERE id = %s AND status = 'open'
                    """,
                    (
                        live_px,
                        ret_pct,
                        pnl_usd,
                        r_mult,
                        mark_source,
                        pid,
                    ),
                )
        conn.commit()

    return {
        "skipped": False,
        "stocks_feed": eq_feed,
        "options_feed": opt_feed,
        "universe_bars_sync": universe_sync,
        "active_options_sync": options_sync,
        "open_positions": len(open_positions),
        "marked": marked,
        "exits_triggered": len(exits),
        "exits": exits,
        "checked_at": now_utc.isoformat(),
    }
