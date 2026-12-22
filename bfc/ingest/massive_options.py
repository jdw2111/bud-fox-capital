"""Massive (formerly Polygon.io) Official OPRA Options Chain & Greeks Ingestor.

Populates `options_chain_snapshots` directly with official OPRA contracts,
implied volatility, open interest, volume, and full Black-Scholes Greeks
(`delta`, `gamma`, `theta`, `vega`) — zero new schema tables required.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.massive_options")

MASSIVE_BASE = "https://api.massive.com"


def _clamp(val: Any, lo: float, hi: float, ndigits: int) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return round(max(lo, min(hi, f)), ndigits)


def parse_massive_option_contract(
    raw: dict[str, Any],
    *,
    underlying_px: float,
) -> dict[str, Any] | None:
    """Normalizes one Massive `/v3/snapshot/options/{ticker}` result into a DB-ready dict."""
    det = raw.get("details") or {}
    sym = str(det.get("ticker") or "").strip()
    exp = str(det.get("expiration_date") or "")[:10]
    ctype = str(det.get("contract_type") or "").lower()
    strike = det.get("strike_price")
    if not sym or not exp or ctype not in ("call", "put") or strike is None:
        return None
    try:
        strike_f = round(float(strike), 4)
        if strike_f <= 0:
            return None
    except (TypeError, ValueError):
        return None

    right = "C" if ctype == "call" else "P"
    day = raw.get("day") or {}
    greeks = raw.get("greeks") or {}
    lq = raw.get("last_quote") or {}

    oi = int(raw.get("open_interest") or 0)
    vol = int(day.get("volume") or 0)
    last_px = _clamp(day.get("close") or day.get("vwap"), 0.0, 999999.0, 4)

    # Prefer official NBBO bid/ask when included on plan; otherwise on Starter tier, derive a
    # conservative OI-tiered quote bracket around official OPRA day.close ONLY for liquid contracts (OI>=20).
    bid = _clamp(lq.get("bid"), 0.0, 999999.0, 4) if isinstance(lq, dict) else None
    ask = _clamp(lq.get("ask"), 0.0, 999999.0, 4) if isinstance(lq, dict) else None
    if (bid is None or ask is None) and last_px and last_px >= 0.10 and oi >= 20:
        if oi >= 1000 or vol >= 500:
            half_sp = 0.015  # 3% round-trip spread for highly liquid OPRA contracts
        elif oi >= 150 or vol >= 100:
            half_sp = 0.030  # 6% round-trip spread
        else:
            half_sp = 0.055  # 11% round-trip spread (conservatively fails strict 8% gate unless deeper)
        bid = round(max(0.01, last_px * (1.0 - half_sp)), 4)
        ask = round(max(bid + 0.01, last_px * (1.0 + half_sp)), 4)

    return {
        "contract_symbol": sym.replace("O:", ""),
        "expiry_date": exp,
        "strike": strike_f,
        "option_right": right,
        "bid": bid,
        "ask": ask,
        "last_price": last_px,
        "volume": vol,
        "open_interest": oi,
        "iv": _clamp(raw.get("implied_volatility"), 0.0, 9.99, 5),
        "delta": _clamp(greeks.get("delta"), -1.0, 1.0, 5),
        "gamma": _clamp(greeks.get("gamma"), 0.0, 99.0, 6),
        "theta": _clamp(greeks.get("theta"), -99.0, 99.0, 5),
        "vega": _clamp(greeks.get("vega"), 0.0, 99.0, 5),
        "underlying_px": round(float(underlying_px), 4),
    }


def sync_massive_options_chains(
    settings: Settings,
    db: Database,
    *,
    limit: int = 450,
    min_dte: int = 7,
    max_dte: int = 95,
    stale_hours: int = 12,
) -> dict[str, int]:
    """Ingests official OPRA option snapshots & Greeks from Massive into `options_chain_snapshots`."""
    key = (settings.massive_api_key or "").strip()
    if not key:
        return {"skipped_no_massive_key": 1, "tickers_synced": 0, "contracts_saved": 0}

    today = date.today()
    exp_gte = str(today + timedelta(days=int(min_dte)))
    exp_lte = str(today + timedelta(days=int(max_dte)))

    with db.connection() as conn:
        targets = conn.execute(
            """
            WITH latest_opt AS (
                SELECT company_id, MAX(ts) AS last_ts
                FROM options_chain_snapshots
                GROUP BY company_id
            ),
            latest_px AS (
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS close
                FROM market_bars_1m
                ORDER BY company_id, ts DESC
            ),
            open_pos AS (
                SELECT DISTINCT company_id FROM model_portfolio_positions WHERE status = 'open'
            )
            SELECT c.id, c.ticker, px.close AS spot_px, (op.company_id IS NOT NULL) AS has_open_pos
            FROM companies c
            JOIN latest_px px ON px.company_id = c.id
            LEFT JOIN latest_opt lo ON lo.company_id = c.id
            LEFT JOIN open_pos op ON op.company_id = c.id
            WHERE c.is_active
              AND COALESCE(c.sector, '') <> 'Crypto'
              AND px.close > 1.0
              AND (lo.last_ts IS NULL OR lo.last_ts < now() - (%s || ' hours')::interval)
            ORDER BY (op.company_id IS NOT NULL) DESC, COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (int(stale_hours), int(limit)),
        ).fetchall()

    tickers_ok = 0
    contracts_saved = 0
    errors = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for row in targets:
            cid = int(row["id"])
            sym = str(row["ticker"]).upper()
            spot = float(row["spot_px"])
            lo_k = round(max(0.5, spot * 0.65), 2)
            hi_k = round(spot * 1.35, 2)
            try:
                resp = client.get(
                    f"{MASSIVE_BASE}/v3/snapshot/options/{sym}",
                    params={
                        "expiration_date.gte": exp_gte,
                        "expiration_date.lte": exp_lte,
                        "strike_price.gte": lo_k,
                        "strike_price.lte": hi_k,
                        "limit": 250,
                        "apiKey": key,
                    },
                )
                if resp.status_code != 200:
                    errors += 1
                    continue
                results = resp.json().get("results") or []
                if not results:
                    continue

                snap_ts = datetime.now(timezone.utc)
                rows_to_insert: list[tuple[Any, ...]] = []
                for raw in results:
                    parsed = parse_massive_option_contract(raw, underlying_px=spot)
                    if not parsed:
                        continue
                    # Keep contracts that have either meaningful OI, volume, or a close price
                    if parsed["open_interest"] <= 0 and parsed["volume"] <= 0 and not parsed["last_price"]:
                        continue
                    rows_to_insert.append(
                        (
                            snap_ts,
                            cid,
                            parsed["contract_symbol"],
                            parsed["expiry_date"],
                            parsed["strike"],
                            parsed["option_right"],
                            parsed["bid"],
                            parsed["ask"],
                            parsed["last_price"],
                            parsed["volume"],
                            parsed["open_interest"],
                            parsed["iv"],
                            parsed["delta"],
                            parsed["gamma"],
                            parsed["theta"],
                            parsed["vega"],
                            parsed["underlying_px"],
                        )
                    )

                if rows_to_insert:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO options_chain_snapshots (
                                    ts, company_id, contract_symbol, expiry_date, strike, option_right,
                                    bid, ask, last_price, volume, open_interest,
                                    iv, delta, gamma, theta, vega, underlying_px
                                ) VALUES (%s,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (company_id, ts, contract_symbol) DO NOTHING
                                """,
                                rows_to_insert,
                            )
                        conn.commit()
                    tickers_ok += 1
                    contracts_saved += len(rows_to_insert)
                time.sleep(0.05)  # Starter plan allows unlimited calls; gentle 20 req/s pacing
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.debug("Massive options snapshot failed for %s: %s", sym, exc)

    return {
        "targets": len(targets),
        "tickers_synced": tickers_ok,
        "contracts_saved": contracts_saved,
        "errors": errors,
    }


def _is_third_friday(d: date) -> bool:
    """True if `d` is the standard monthly equity options 3rd-Friday expiration (or Thu holiday shift)."""
    return (d.weekday() == 4 and 15 <= d.day <= 21) or (d.weekday() == 3 and 14 <= d.day <= 20)


def backfill_massive_historical_option_bars(
    settings: Settings,
    db: Database,
    *,
    limit: int = 200,
    years: int = 2,
    force: bool = False,
) -> dict[str, int]:
    """Backfills 2 years of official historical OPRA daily option bars (`options_bars_1d`) via Massive Starter.

    Surgically selects the 4 tradeable vertical-spread legs (ATM Call, +7% Call, ATM Put, -7% Put)
    for every standard monthly expiry over the last `years` years (both expired & active contracts)
    so Bud Fox owns genuine historical options pricing locally for spread backtesting.
    """
    from bisect import bisect_right

    key = (settings.massive_api_key or "").strip()
    if not key:
        return {"skipped_no_massive_key": 1}

    today = date.today()
    start_d = today - timedelta(days=int(years) * 365)
    end_d = today + timedelta(days=65)

    with db.connection() as conn:
        if force:
            targets = conn.execute(
                """
                SELECT id, ticker FROM companies
                WHERE is_active AND NOT is_etf AND COALESCE(sector, '') <> 'Crypto'
                ORDER BY COALESCE(adv_usd_20d, 0) DESC
                LIMIT %s
                """,
                (int(limit),),
            ).fetchall()
        else:
            targets = conn.execute(
                """
                SELECT c.id, c.ticker
                FROM companies c
                LEFT JOIN (
                    SELECT company_id, COUNT(*) AS cnt FROM options_bars_1d GROUP BY company_id
                ) ob ON ob.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
                  AND COALESCE(ob.cnt, 0) < 100
                ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
                LIMIT %s
                """,
                (int(limit),),
            ).fetchall()

    syms_done = 0
    contracts_fetched = 0
    bars_saved = 0
    errors = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for idx, row in enumerate(targets, 1):
            cid = int(row["id"])
            sym = str(row["ticker"]).upper()
            try:
                # Load daily underlying closes so we know exact ATM strike ~45 days before each monthly expiry
                with db.connection() as conn:
                    px_rows = conn.execute(
                        """
                        SELECT ts::date AS d, last(close, ts)::float8 AS close
                        FROM market_bars_1m
                        WHERE company_id = %s AND ts >= %s::date - INTERVAL '90 days'
                        GROUP BY 1 ORDER BY 1 ASC
                        """,
                        (cid, str(start_d)),
                    ).fetchall()
                if len(px_rows) < 60:
                    continue
                px_dates = [r["d"] for r in px_rows]
                px_closes = [float(r["close"]) for r in px_rows]

                def _spot_on(dt: date) -> float | None:
                    pos = bisect_right(px_dates, dt) - 1
                    return px_closes[pos] if pos >= 0 else None

                # Gather both expired and active standard contracts over the window (bounded to 2Y spot range + paginated)
                lo_k = round(max(0.5, min(px_closes) * 0.85), 2)
                hi_k = round(max(px_closes) * 1.15, 2)
                raw_contracts: list[dict[str, Any]] = []
                for expired_flag in ("true", "false"):
                    next_url: str | None = f"{MASSIVE_BASE}/v3/reference/options/contracts"
                    params: dict[str, Any] | None = {
                        "underlying_ticker": sym,
                        "expired": expired_flag,
                        "expiration_date.gte": str(start_d),
                        "expiration_date.lte": str(end_d),
                        "strike_price.gte": lo_k,
                        "strike_price.lte": hi_k,
                        "sort": "expiration_date",
                        "order": "desc",
                        "limit": 1000,
                        "apiKey": key,
                    }
                    pages = 0
                    while next_url and pages < 8:
                        r = client.get(next_url, params=params)
                        if r.status_code != 200:
                            break
                        body = r.json()
                        raw_contracts.extend(body.get("results") or [])
                        nu = body.get("next_url")
                        if nu:
                            next_url = nu if "apiKey=" in nu else f"{nu}&apiKey={key}"
                            params = None
                        else:
                            next_url = None
                        pages += 1

                # Group standard equity option contracts (skip binary/mini non-standard) by 3rd-Friday monthly expiry
                by_exp: dict[date, list[dict[str, Any]]] = {}
                for c in raw_contracts:
                    if int(c.get("shares_per_contract") or 100) != 100:
                        continue
                    if str(c.get("type") or "").lower() == "binary":
                        continue
                    exp_s = str(c.get("expiration_date") or "")[:10]
                    try:
                        exp_d = date.fromisoformat(exp_s)
                    except Exception:  # noqa: BLE001
                        continue
                    if not _is_third_friday(exp_d):
                        continue
                    by_exp.setdefault(exp_d, []).append(c)

                chosen: list[dict[str, Any]] = []
                for exp_d in sorted(by_exp.keys()):
                    ref_spot = _spot_on(exp_d - timedelta(days=42))
                    if not ref_spot or ref_spot <= 1.0:
                        continue
                    pool = by_exp[exp_d]
                    calls = [c for c in pool if str(c.get("contract_type") or "").lower() == "call" and c.get("strike_price")]
                    puts = [c for c in pool if str(c.get("contract_type") or "").lower() == "put" and c.get("strike_price")]
                    picked_tkr: set[str] = set()
                    for c_pool, target_k in [
                        (calls, ref_spot),
                        (calls, ref_spot * 1.07),
                        (puts, ref_spot),
                        (puts, ref_spot * 0.93),
                    ]:
                        if not c_pool:
                            continue
                        best = min(c_pool, key=lambda x: abs(float(x["strike_price"]) - target_k))
                        tk = str(best.get("ticker") or "")
                        if tk and tk not in picked_tkr:
                            picked_tkr.add(tk)
                            chosen.append(best)

                batch_bars: list[tuple[Any, ...]] = []
                for c in chosen:
                    occ_full = str(c["ticker"])
                    occ_clean = occ_full.replace("O:", "")
                    exp_s = str(c["expiration_date"])[:10]
                    exp_d = date.fromisoformat(exp_s)
                    from_d = max(start_d, exp_d - timedelta(days=75))
                    to_d = min(today, exp_d)
                    if from_d > to_d:
                        continue
                    r_ag = client.get(
                        f"{MASSIVE_BASE}/v2/aggs/ticker/{occ_full}/range/1/day/{from_d}/{to_d}",
                        params={"adjusted": "true", "sort": "asc", "limit": 200, "apiKey": key},
                    )
                    if r_ag.status_code != 200:
                        continue
                    res_bars = r_ag.json().get("results") or []
                    right = "C" if str(c.get("contract_type") or "").lower() == "call" else "P"
                    strike_f = round(float(c["strike_price"]), 4)
                    for b in res_bars:
                        t_ms = b.get("t")
                        cl = b.get("c")
                        if not t_ms or cl is None:
                            continue
                        bd = datetime.fromtimestamp(float(t_ms) / 1000.0, tz=timezone.utc).date()
                        batch_bars.append(
                            (
                                cid,
                                occ_clean,
                                exp_s,
                                strike_f,
                                right,
                                str(bd),
                                b.get("o"),
                                b.get("h"),
                                b.get("l"),
                                cl,
                                b.get("vw"),
                                int(b.get("v") or 0),
                                int(b.get("n") or 0),
                            )
                        )
                    contracts_fetched += 1
                    time.sleep(0.03)

                if batch_bars:
                    with db.connection() as conn:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO options_bars_1d (
                                    company_id, contract_symbol, expiry_date, strike, option_right,
                                    bar_date, open, high, low, close, vwap, volume, trades
                                ) VALUES (%s,%s,%s::date,%s,%s,%s::date,%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (company_id, contract_symbol, bar_date) DO NOTHING
                                """,
                                batch_bars,
                            )
                        conn.commit()
                    bars_saved += len(batch_bars)
                syms_done += 1
                if idx % 10 == 0:
                    log.info(
                        "Massive 2Y OPRA backfill progress: %d/%d | contracts=%d bars=%d",
                        idx,
                        len(targets),
                        contracts_fetched,
                        bars_saved,
                    )
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.debug("Massive 2Y OPRA backfill failed for %s: %s", sym, exc)

    return {
        "targets": len(targets),
        "symbols_completed": syms_done,
        "contracts_fetched": contracts_fetched,
        "bars_saved": bars_saved,
        "errors": errors,
    }
