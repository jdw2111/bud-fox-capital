"""Live Futures, Pre-Market Gap Movers & Top Morning News ("Into the Open" Pulse).

Designed to run automatically at 8:55 AM ET and 9:15 AM ET on weekdays (stored in Redis
for <20ms reads) and refresh on-demand during pre-market / regular market hours.

Sources (zero LLM latency):
  - Yahoo Finance v8 live futures & macro quotes (ES=F, NQ=F, RTY=F, YM=F, ^VIX, ^TNX, CL=F, GC=F, DX-Y.NYB)
  - FMP General & Stock News (`/stable/news/general-latest`, `/stable/news/stock-latest`)
  - Alpaca SIP extended-hours / live snapshots across top 100 liquid equities for pre-market gap leaders & laggards
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.premarket_pulse")

ET_TZ = ZoneInfo("America/New_York")
REDIS_KEY = "bfc:premarket_pulse:v1"

FUTURES_WATCH: list[tuple[str, str, str, str]] = [
    # (yahoo_symbol, short_code, label, group)
    ("ES=F", "ES", "S&P 500 Futures", "US Equity Futures"),
    ("NQ=F", "NQ", "Nasdaq 100 Futures", "US Equity Futures"),
    ("RTY=F", "RTY", "Russell 2000 Futures", "US Equity Futures"),
    ("YM=F", "YM", "Dow 30 Futures", "US Equity Futures"),
    ("^VIX", "VIX", "CBOE Volatility", "Volatility & Rates"),
    ("^TNX", "10Y", "US 10Y Yield (%)", "Volatility & Rates"),
    ("CL=F", "WTI", "WTI Crude Oil", "Commodities & FX"),
    ("GC=F", "GOLD", "Gold Futures", "Commodities & FX"),
    ("DX-Y.NYB", "DXY", "US Dollar Index", "Commodities & FX"),
]


def classify_market_session(now_utc: datetime | None = None) -> dict[str, Any]:
    """Classifies current US equity session in ET and minutes until open/close."""
    dt_et = (now_utc or datetime.now(timezone.utc)).astimezone(ET_TZ)
    wd = dt_et.weekday()
    mins = dt_et.hour * 60 + dt_et.minute
    open_m = 9 * 60 + 30
    close_m = 16 * 60
    pre_m = 4 * 60
    after_m = 20 * 60

    if wd >= 5:
        return {"code": "weekend", "label": "WEEKEND · FUTURES / CLOSED", "et_time": dt_et.strftime("%I:%M %p ET")}
    if pre_m <= mins < open_m:
        to_open = open_m - mins
        return {
            "code": "premarket",
            "label": f"PRE-MARKET · OPENS IN {to_open}M",
            "minutes_to_open": to_open,
            "et_time": dt_et.strftime("%I:%M %p ET"),
        }
    if open_m <= mins < close_m:
        return {
            "code": "regular",
            "label": "MARKET OPEN · LIVE",
            "minutes_to_close": close_m - mins,
            "et_time": dt_et.strftime("%I:%M %p ET"),
        }
    if close_m <= mins < after_m:
        return {"code": "afterhours", "label": "AFTER-HOURS", "et_time": dt_et.strftime("%I:%M %p ET")}
    return {"code": "overnight", "label": "OVERNIGHT FUTURES", "et_time": dt_et.strftime("%I:%M %p ET")}


def _fetch_one_yahoo_chart(sym: str, short_code: str, label: str, group: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=2d&interval=15m"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BudFoxCapital/1.0)"}
    try:
        with httpx.Client(timeout=6.0, headers=headers) as cli:
            r = cli.get(url)
        if r.status_code != 200:
            return {"symbol": sym, "code": short_code, "label": label, "group": group, "price": None, "chg": None, "chg_pct": None}
        meta = ((r.json().get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        if price is not None and prev is not None and float(prev) > 0:
            p = float(price)
            pc = float(prev)
            chg = round(p - pc, 2)
            chg_pct = round(((p / pc) - 1.0) * 100.0, 2)
            return {
                "symbol": sym,
                "code": short_code,
                "label": label,
                "group": group,
                "price": round(p, 2),
                "prev_close": round(pc, 2),
                "chg": chg,
                "chg_pct": chg_pct,
            }
    except Exception as exc:  # noqa: BLE001
        log.debug("Yahoo chart fetch failed for %s: %s", sym, exc)
    return {"symbol": sym, "code": short_code, "label": label, "group": group, "price": None, "chg": None, "chg_pct": None}


def fetch_live_futures_quotes() -> list[dict[str, Any]]:
    """Fetches live US equity index futures, VIX, 10Y yield, oil, gold & DXY in parallel (<0.6s)."""
    with ThreadPoolExecutor(max_workers=9) as ex:
        futs = [ex.submit(_fetch_one_yahoo_chart, s, c, lbl, grp) for s, c, lbl, grp in FUTURES_WATCH]
        return [f.result() for f in futs]


def fetch_morning_headlines(settings: Settings, covered_tickers: set[str]) -> list[dict[str, Any]]:
    """Pulls latest macro & stock market headlines from FMP (general-latest + stock-latest)."""
    key = (settings.fmp_api_key or "").strip()
    if not key:
        return []
    urls = [
        ("Macro & Markets", f"https://financialmodelingprep.com/stable/news/general-latest?limit=14&apikey={key}"),
        ("Equities", f"https://financialmodelingprep.com/stable/news/stock-latest?limit=24&apikey={key}"),
    ]

    def _get(cat: str, u: str) -> list[dict[str, Any]]:
        try:
            with httpx.Client(timeout=7.0) as cli:
                r = cli.get(u)
            if r.status_code != 200:
                return []
            arr = r.json()
            if not isinstance(arr, list):
                return []
            return [{**item, "_cat": cat} for item in arr if isinstance(item, dict)]
        except Exception:  # noqa: BLE001
            return []

    with ThreadPoolExecutor(max_workers=2) as ex:
        res_lists = list(ex.map(lambda p: _get(p[0], p[1]), urls))

    general_raw = res_lists[0] if len(res_lists) > 0 else []
    stock_raw = res_lists[1] if len(res_lists) > 1 else []

    seen_titles: set[str] = set()
    macro_stories: list[dict[str, Any]] = []
    stock_stories: list[dict[str, Any]] = []

    def _norm_item(raw: dict[str, Any], cat: str) -> dict[str, Any] | None:
        title = str(raw.get("title") or "").strip()
        if not title:
            return None
        tkey = title.lower()[:90]
        if tkey in seen_titles:
            return None
        seen_titles.add(tkey)
        sym = str(raw.get("symbol") or "").strip().upper() or None
        pub = str(raw.get("publishedDate") or "").strip()
        pub_short = pub[5:16] if len(pub) >= 16 else pub
        return {
            "title": title,
            "site": str(raw.get("site") or raw.get("publisher") or "").replace("www.", ""),
            "published_at": pub,
            "published_short": pub_short,
            "symbol": sym,
            "in_universe": bool(sym and sym in covered_tickers),
            "category": cat,
            "url": str(raw.get("url") or ""),
        }

    for item in general_raw:
        n = _norm_item(item, "Macro")
        if n:
            macro_stories.append(n)

    # Prioritize stock headlines on covered universe tickers first
    stock_raw.sort(key=lambda x: (0 if str(x.get("symbol") or "").upper() in covered_tickers else 1))
    for item in stock_raw:
        n = _norm_item(item, "Equities")
        if n:
            stock_stories.append(n)

    # Mix top 5 macro + top 5 covered equity headlines
    combined = macro_stories[:5] + stock_stories[:5]
    combined.sort(key=lambda x: str(x.get("published_at") or ""), reverse=True)
    return combined[:10]


def fetch_premarket_gap_movers(db: Database, settings: Settings) -> dict[str, Any]:
    """Computes live pre-market / intraday movers across top 100 liquid covered equities via Alpaca SIP."""
    from bfc.ops.alpaca_market_data import fetch_live_equity_quotes, resolve_platform_market_data_credentials

    api_key, api_secret = resolve_platform_market_data_credentials(settings)
    if not api_key or not api_secret:
        return {"gainers": [], "losers": [], "checked": 0}

    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT c.ticker, c.name, c.sector,
                   b0.close::float8 AS last_bar_close,
                   b0.ts::date AS last_bar_date,
                   b1.close::float8 AS prev_bar_close
            FROM companies c
            LEFT JOIN LATERAL (
                SELECT close, ts FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
            ) b0 ON true
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 1 LIMIT 1
            ) b1 ON true
            WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
              AND b0.close IS NOT NULL AND b0.close > 2
            ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT 100
            """
        ).fetchall()

    if not rows:
        return {"gainers": [], "losers": [], "checked": 0}

    today_et = datetime.now(ET_TZ).date()
    tickers = [str(r["ticker"]).upper() for r in rows]
    quotes, feed = fetch_live_equity_quotes(api_key, api_secret, tickers, prefer_sip=True)

    movers: list[dict[str, Any]] = []
    for r in rows:
        tkr = str(r["ticker"]).upper()
        q = quotes.get(tkr)
        if not q or not q.get("mark_px"):
            continue
        live_px = float(q["mark_px"])
        # If today's bar already exists, compare against yesterday's close (prev_bar_close); otherwise last_bar_close
        ref_close = (
            float(r["prev_bar_close"])
            if (r["last_bar_date"] == today_et and r.get("prev_bar_close"))
            else float(r["last_bar_close"])
        )
        if ref_close <= 0:
            continue
        chg_pct = round(((live_px / ref_close) - 1.0) * 100.0, 2)
        if abs(chg_pct) > 45.0:
            continue  # guard bad split/tick
        movers.append(
            {
                "ticker": tkr,
                "name": r["name"] or tkr,
                "sector": r["sector"] or "",
                "price": round(live_px, 2),
                "prev_close": round(ref_close, 2),
                "chg_pct": chg_pct,
            }
        )

    gainers = sorted([m for m in movers if m["chg_pct"] > 0.25], key=lambda x: -x["chg_pct"])[:5]
    losers = sorted([m for m in movers if m["chg_pct"] < -0.25], key=lambda x: x["chg_pct"])[:5]
    adv = sum(1 for m in movers if m["chg_pct"] > 0)
    dec = sum(1 for m in movers if m["chg_pct"] < 0)
    return {
        "feed": feed,
        "checked": len(movers),
        "advancing": adv,
        "declining": dec,
        "gainers": gainers,
        "losers": losers,
    }


def build_into_the_open_narrative(
    futures: list[dict[str, Any]],
    movers: dict[str, Any],
    session: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic plain-English setup describing where the market is heading into the open."""
    fmap = {f["code"]: f for f in futures}
    es = fmap.get("ES", {}).get("chg_pct")
    nq = fmap.get("NQ", {}).get("chg_pct")
    rty = fmap.get("RTY", {}).get("chg_pct")
    vix = fmap.get("VIX", {}).get("price")
    vix_chg = fmap.get("VIX", {}).get("chg_pct")
    tnx = fmap.get("10Y", {}).get("price")
    tnx_chg = fmap.get("10Y", {}).get("chg")

    eq_moves = [x for x in (es, nq, rty) if x is not None]
    avg_fut = sum(eq_moves) / len(eq_moves) if eq_moves else 0.0

    if avg_fut >= 0.65:
        bias_code, bias_label = "bull", "RISK-ON GAP HIGHER IMPLIED"
    elif avg_fut >= 0.15:
        bias_code, bias_label = "bull", "CONSTRUCTIVE / HIGHER OPEN IMPLIED"
    elif avg_fut <= -0.65:
        bias_code, bias_label = "bear", "RISK-OFF GAP LOWER IMPLIED"
    elif avg_fut <= -0.15:
        bias_code, bias_label = "bear", "SOFT / DEFENSIVE OPEN IMPLIED"
    else:
        bias_code, bias_label = "gold", "FLAT / ROTATIONAL OPEN IMPLIED"

    parts: list[str] = []
    idx_str = ", ".join(
        f"{c} {fmap[c]['chg_pct']:+.2f}%"
        for c in ("ES", "NQ", "RTY")
        if fmap.get(c, {}).get("chg_pct") is not None
    )
    if idx_str:
        lead = "Tech/growth leading" if (nq is not None and es is not None and nq > es + 0.1) else (
            "Small-caps leading" if (rty is not None and es is not None and rty > es + 0.1) else (
                "Large-cap value holding best" if (nq is not None and es is not None and nq < es - 0.1) else "Broadly aligned across indices"
            )
        )
        parts.append(f"US index futures: {idx_str} ({lead}).")

    if vix is not None or tnx is not None:
        m_bits = []
        if vix is not None:
            m_bits.append(f"VIX at {vix:.1f}" + (f" ({vix_chg:+.1f}%)" if vix_chg is not None else ""))
        if tnx is not None:
            m_bits.append(f"10Y yield {tnx:.2f}%" + (f" ({tnx_chg:+.2f})" if tnx_chg is not None else ""))
        parts.append(" · ".join(m_bits) + ".")

    chk = int(movers.get("checked") or 0)
    if chk >= 10:
        adv = int(movers.get("advancing") or 0)
        adv_pct = round(100.0 * adv / chk)
        top_g = (movers.get("gainers") or [None])[0]
        top_l = (movers.get("losers") or [None])[0]
        g_note = f" Top movers: {top_g['ticker']} {top_g['chg_pct']:+.1f}%" if top_g else ""
        l_note = f", {top_l['ticker']} {top_l['chg_pct']:+.1f}%" if top_l else ""
        parts.append(f"Early breadth: {adv_pct}% of top {chk} liquid stocks green.{g_note}{l_note}.")

    return {
        "bias_code": bias_code,
        "bias_label": bias_label,
        "session_label": session.get("label", ""),
        "summary": " ".join(parts) if parts else "Live futures & pre-market quotes refreshing.",
    }


def _get_redis(settings: Settings):
    try:
        import redis

        return redis.Redis(
            host=settings.redis_host,
            port=settings.redis_port,
            password=settings.redis_password or None,
            decode_responses=True,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )
    except Exception:  # noqa: BLE001
        return None


def sync_premarket_pulse(db: Database, settings: Settings) -> dict[str, Any]:
    """Fetches fresh futures, pre-market gap movers & top morning news and stores snapshot in Redis."""
    now_utc = datetime.now(timezone.utc)
    session = classify_market_session(now_utc)

    with db.connection() as conn:
        tkr_rows = conn.execute("SELECT ticker FROM companies WHERE is_active").fetchall()
        today_cats = conn.execute(
            """
            SELECT DISTINCT ON (c.ticker, ce.event_type)
                   c.ticker, c.name, c.sector, ce.event_type, ce.title, ce.event_date
            FROM corporate_events ce
            JOIN companies c ON c.id = ce.company_id
            WHERE ce.event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 1
            ORDER BY c.ticker, ce.event_type, ce.event_date ASC
            LIMIT 10
            """
        ).fetchall()
    covered_tickers = {str(r["ticker"]).upper() for r in tkr_rows}

    with ThreadPoolExecutor(max_workers=3) as ex:
        f_fut = ex.submit(fetch_live_futures_quotes)
        f_news = ex.submit(fetch_morning_headlines, settings, covered_tickers)
        f_mov = ex.submit(fetch_premarket_gap_movers, db, settings)
        futures = f_fut.result()
        headlines = f_news.result()
        movers = f_mov.result()

    narrative = build_into_the_open_narrative(futures, movers, session)
    payload: dict[str, Any] = {
        "updated_at": now_utc.isoformat(),
        "updated_et": now_utc.astimezone(ET_TZ).strftime("%b %d · %I:%M %p ET"),
        "session": session,
        "narrative": narrative,
        "futures": futures,
        "headlines": headlines,
        "movers": movers,
        "today_catalysts": [
            {
                "ticker": r["ticker"],
                "name": r["name"] or r["ticker"],
                "sector": r["sector"] or "",
                "event_type": r["event_type"],
                "title": r["title"],
                "event_date": str(r["event_date"]),
            }
            for r in today_cats
        ],
    }

    rcli = _get_redis(settings)
    if rcli is not None:
        try:
            rcli.setex(REDIS_KEY, 18 * 3600, json.dumps(payload))
        except Exception as exc:  # noqa: BLE001
            log.debug("Redis cache write skipped: %s", exc)
    return payload


def get_premarket_pulse(db: Database, settings: Settings, *, force: bool = False) -> dict[str, Any]:
    """Returns cached pre-market pulse from Redis if fresh, else refreshes live."""
    now_utc = datetime.now(timezone.utc)
    session = classify_market_session(now_utc)
    max_age_sec = 300 if session["code"] in ("premarket", "regular") else 1800

    if not force:
        rcli = _get_redis(settings)
        if rcli is not None:
            try:
                raw = rcli.get(REDIS_KEY)
                if raw:
                    cached = json.loads(raw)
                    ts_s = cached.get("updated_at")
                    if ts_s:
                        age = (now_utc - datetime.fromisoformat(ts_s)).total_seconds()
                        if age <= max_age_sec:
                            # Keep session countdown fresh even when serving cached quotes
                            cached["session"] = session
                            if isinstance(cached.get("narrative"), dict):
                                cached["narrative"]["session_label"] = session.get("label", "")
                            return cached
            except Exception:  # noqa: BLE001
                pass

    return sync_premarket_pulse(db, settings)
