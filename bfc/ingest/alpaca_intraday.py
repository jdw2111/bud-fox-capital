"""Hourly Intraday OHLCV + VWAP Ingestor via Existing Alpaca Market Data Feed ($0).

Uses the user's configured Alpaca Paper API credentials against Alpaca's free
market data API (`https://data.alpaca.markets/v2/stocks/bars` IEX feed and
`https://data.alpaca.markets/v1beta3/crypto/us/bars`) in 35-symbol batches to
populate `market_bars_1h` with hourly bars + VWAP for top liquid equities & crypto.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.alpaca_intraday")

STOCKS_BARS_URL = "https://data.alpaca.markets/v2/stocks/bars"
CRYPTO_BARS_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"


def ingest_alpaca_hourly_bars(
    settings: Settings,
    db: Database,
    *,
    equity_limit: int = 800,
    days: int = 45,
    batch_size: int = 15,
) -> dict[str, Any]:
    """Pulls hourly OHLCV + VWAP bars for top liquid equities + crypto into `market_bars_1h`."""
    if not settings.alpaca_api_key or not settings.alpaca_api_secret:
        raise ValueError("ALPACA_API_KEY / ALPACA_API_SECRET required for hourly bar ingestion")

    headers = {
        "APCA-API-KEY-ID": settings.alpaca_api_key,
        "APCA-API-SECRET-KEY": settings.alpaca_api_secret,
    }
    start_iso = (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with db.connection() as conn:
        equities = conn.execute(
            """
            SELECT id, ticker
            FROM companies
            WHERE is_active = TRUE
              AND COALESCE(sector, '') <> 'Crypto'
              AND ticker ~ '^[A-Z]{1,5}$'
            ORDER BY COALESCE(adv_usd_20d, 0) DESC, COALESCE(market_cap_usd, 0) DESC
            LIMIT %s
            """,
            (int(equity_limit),),
        ).fetchall()

        cryptos = conn.execute(
            """
            SELECT id, ticker
            FROM companies
            WHERE is_active = TRUE AND sector = 'Crypto'
            ORDER BY COALESCE(market_cap_usd, 0) DESC
            LIMIT 30
            """
        ).fetchall()

    eq_map = {str(r["ticker"]).upper(): int(r["id"]) for r in equities}
    eq_tickers = list(eq_map.keys())
    bars_saved = 0
    symbols_ok: set[str] = set()
    errors = 0

    with httpx.Client(headers=headers, timeout=30.0) as client:
        # 1. Probe SIP vs IEX once up front, then fetch full pagination per small batch (no mid-batch truncation!)
        eq_feed = "sip"
        try:
            probe = client.get(
                STOCKS_BARS_URL,
                params={"symbols": "SPY", "timeframe": "1Hour", "start": start_iso, "end": end_iso, "limit": 10, "feed": "sip"},
            )
            if probe.status_code in (401, 403):
                log.info("Alpaca hourly bars SIP returned %s; falling back to IEX feed", probe.status_code)
                eq_feed = "iex"
        except Exception:  # noqa: BLE001
            pass

        # For deep multi-year backfills, skip tickers already fully populated for the requested window
        skip_cids: set[int] = set()
        if int(days) >= 365:
            min_expected = int(int(days) * 4.5)
            with db.connection() as conn:
                done_rows = conn.execute(
                    """
                    SELECT company_id
                    FROM market_bars_1h
                    WHERE ts >= %s::timestamptz
                    GROUP BY company_id
                    HAVING COUNT(*) >= %s
                    """,
                    (start_iso, min_expected),
                ).fetchall()
                skip_cids = {int(r["company_id"]) for r in done_rows}

        todo_tickers = [t for t in eq_tickers if eq_map[t] not in skip_cids]
        if skip_cids:
            log.info(
                "Alpaca hourly %s resume: skipping %d already-backfilled tickers, fetching %d remaining",
                eq_feed.upper(),
                len(skip_cids),
                len(todo_tickers),
            )

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _fetch_one_ticker(sym: str) -> tuple[str, list[tuple[Any, ...]], bool]:
            cid = eq_map[sym]
            rows_out: list[tuple[Any, ...]] = []
            page_token: str | None = None
            pages = 0
            with httpx.Client(headers=headers, timeout=30.0) as tcli:
                while pages < 250:
                    pages += 1
                    params: dict[str, Any] = {
                        "timeframe": "1Hour",
                        "start": start_iso,
                        "end": end_iso,
                        "limit": 10000,
                        "adjustment": "split",
                        "feed": eq_feed,
                    }
                    if page_token:
                        params["page_token"] = page_token
                    resp = tcli.get(f"https://data.alpaca.markets/v2/stocks/{sym}/bars", params=params)
                    resp.raise_for_status()
                    data = resp.json() or {}
                    for b in data.get("bars") or []:
                        rows_out.append(
                            (
                                cid,
                                b["t"],
                                float(b["o"]),
                                float(b["h"]),
                                float(b["l"]),
                                float(b["c"]),
                                int(b.get("v") or 0),
                                float(b["vw"]) if b.get("vw") is not None else None,
                            )
                        )
                    page_token = data.get("next_page_token")
                    if not page_token:
                        break
            return sym, rows_out, True

        done_cnt = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {pool.submit(_fetch_one_ticker, sym): sym for sym in todo_tickers}
            for fut in as_completed(futs):
                sym = futs[fut]
                done_cnt += 1
                try:
                    _s, sym_rows, _ok = fut.result()
                    if sym_rows:
                        symbols_ok.add(sym)
                        with db.connection() as conn:
                            with conn.cursor() as cur:
                                cur.executemany(
                                    """
                                    INSERT INTO market_bars_1h (company_id, ts, open, high, low, close, volume, vwap)
                                    VALUES (%s, %s::timestamptz, %s, %s, %s, %s, %s, %s)
                                    ON CONFLICT (company_id, ts) DO UPDATE SET
                                        open = EXCLUDED.open,
                                        high = EXCLUDED.high,
                                        low = EXCLUDED.low,
                                        close = EXCLUDED.close,
                                        volume = EXCLUDED.volume,
                                        vwap = COALESCE(EXCLUDED.vwap, market_bars_1h.vwap)
                                    """,
                                    sym_rows,
                                )
                            conn.commit()
                        bars_saved += len(sym_rows)
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    log.warning("Alpaca hourly skip %s: %s", sym, exc)
                if done_cnt % 50 == 0 or done_cnt == len(todo_tickers):
                    log.info(
                        "Alpaca hourly %s progress: %d/%d remaining (bars_saved=%d, symbols_ok=%d, errors=%d)",
                        eq_feed.upper(),
                        done_cnt,
                        len(todo_tickers),
                        bars_saved,
                        len(symbols_ok),
                        errors,
                    )

        # 2. Crypto hourly bars (e.g., BTC/USD, ETH/USD, SOL/USD)
        crypto_pairs = {f"{str(r['ticker']).upper()}/USD": int(r["id"]) for r in cryptos}
        if crypto_pairs:
            try:
                resp = client.get(
                    CRYPTO_BARS_URL,
                    params={
                        "symbols": ",".join(list(crypto_pairs.keys())[:20]),
                        "timeframe": "1Hour",
                        "start": start_iso,
                        "end": end_iso,
                        "limit": 10000,
                    },
                )
                if resp.status_code == 200:
                    bars_by_sym = resp.json().get("bars") or {}
                    c_rows: list[tuple[Any, ...]] = []
                    for pair, blist in bars_by_sym.items():
                        cid = crypto_pairs.get(pair.upper())
                        if not cid or not blist:
                            continue
                        symbols_ok.add(pair.split("/")[0])
                        for b in blist:
                            c_rows.append(
                                (
                                    cid,
                                    b["t"],
                                    float(b["o"]),
                                    float(b["h"]),
                                    float(b["l"]),
                                    float(b["c"]),
                                    int(float(b.get("v") or 0)),
                                    float(b["vw"]) if b.get("vw") is not None else None,
                                )
                            )
                    if c_rows:
                        with db.connection() as conn:
                            with conn.cursor() as cur:
                                cur.executemany(
                                    """
                                    INSERT INTO market_bars_1h (company_id, ts, open, high, low, close, volume, vwap)
                                    VALUES (%s, %s::timestamptz, %s, %s, %s, %s, %s, %s)
                                    ON CONFLICT (company_id, ts) DO UPDATE SET
                                        close = EXCLUDED.close,
                                        volume = EXCLUDED.volume,
                                        vwap = COALESCE(EXCLUDED.vwap, market_bars_1h.vwap)
                                    """,
                                    c_rows,
                                )
                            conn.commit()
                        bars_saved += len(c_rows)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.warning("Alpaca hourly crypto skip: %s", exc)

    return {"feed": eq_feed, "symbols_updated": len(symbols_ok), "hourly_bars_saved": bars_saved, "errors": errors}
