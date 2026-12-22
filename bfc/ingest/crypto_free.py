"""FREE Institutional Crypto Data Ingestor ($0/month — 100% US-Server Accessible).

Ingests 5 live crypto-native data streams into TimescaleDB & SHA-256 Evidence Snapshots:
  1. 5Y Daily Spot OHLCV (`yfinance` BTC-USD, ETH-USD, ...) -> `market_bars_1m`
  2. Tokenomics & Supply Overhang (`CoinGecko` public markets API) -> FDV/MCap, % circulating, ATH distance
  3. Live Perps Funding, Open Interest & Basis (`Hyperliquid` public API) -> annualized funding, OI, basis bps
  4. On-Chain TVL & Global Stablecoin M2 (`DeFiLlama` public API) -> chain TVL, USDT/USDC net supply
  5. Live Crypto Options & Vol Surface (`Deribit` public API) -> BTC/ETH Call/Put OI, avg IV, skew proxy
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from bfc.db import Database

log = logging.getLogger("bfc.ingest.crypto_free")


def summarize_deribit_options(book_rows: list[dict[str, Any]], spot_px: float | None = None) -> dict[str, Any]:
    """Aggregates Deribit option book rows into Call/Put OI, P/C ratio, IV, skew & top walls."""
    call_oi = 0.0
    put_oi = 0.0
    call_ivs: list[float] = []
    put_ivs: list[float] = []
    call_walls: dict[float, float] = {}
    put_walls: dict[float, float] = {}

    for row in book_rows:
        inst = str(row.get("instrument_name") or "")
        parts = inst.split("-")
        if len(parts) < 4:
            continue
        right = parts[3].upper()
        try:
            strike = float(parts[2])
        except ValueError:
            continue
        oi = float(row.get("open_interest") or 0.0)
        iv = float(row.get("mark_iv") or 0.0)
        if spot_px is None and row.get("underlying_price"):
            spot_px = float(row["underlying_price"])

        near_atm = True
        if spot_px and spot_px > 0:
            near_atm = 0.75 * spot_px <= strike <= 1.25 * spot_px

        if right == "C":
            call_oi += oi
            if oi > 0:
                call_walls[strike] = call_walls.get(strike, 0.0) + oi
            if near_atm and 5.0 < iv < 300.0 and oi > 0:
                call_ivs.append(iv)
        elif right == "P":
            put_oi += oi
            if oi > 0:
                put_walls[strike] = put_walls.get(strike, 0.0) + oi
            if near_atm and 5.0 < iv < 300.0 and oi > 0:
                put_ivs.append(iv)

    avg_call_iv = round(sum(call_ivs) / len(call_ivs), 1) if call_ivs else None
    avg_put_iv = round(sum(put_ivs) / len(put_ivs), 1) if put_ivs else None
    skew_put_minus_call = round(avg_put_iv - avg_call_iv, 1) if (avg_put_iv is not None and avg_call_iv is not None) else None

    top_c = sorted(call_walls.items(), key=lambda x: x[1], reverse=True)[:4]
    top_p = sorted(put_walls.items(), key=lambda x: x[1], reverse=True)[:4]
    return {
        "contracts_scanned": len(book_rows),
        "underlying_px": round(spot_px, 2) if spot_px else None,
        "call_oi": round(call_oi, 1),
        "put_oi": round(put_oi, 1),
        "put_call_oi_ratio": round(put_oi / call_oi, 3) if call_oi > 0 else None,
        "avg_atm_call_iv_pct": avg_call_iv,
        "avg_atm_put_iv_pct": avg_put_iv,
        "iv_skew_put_minus_call_pts": skew_put_minus_call,
        "top_call_walls": [{"strike": s, "oi": round(v, 1)} for s, v in top_c],
        "top_put_walls": [{"strike": s, "oi": round(v, 1)} for s, v in top_p],
    }


def parse_hyperliquid_perps(raw_payload: Any) -> dict[str, dict[str, Any]]:
    """Parses Hyperliquid `metaAndAssetCtxs` into {symbol: funding/OI/basis/volume}."""
    if not isinstance(raw_payload, list) or len(raw_payload) < 2:
        return {}
    universe = (raw_payload[0] or {}).get("universe") or []
    ctxs = raw_payload[1] or []
    out: dict[str, dict[str, Any]] = {}
    for meta, ctx in zip(universe, ctxs):
        sym = str(meta.get("name") or "").upper()
        if not sym or not isinstance(ctx, dict):
            continue
        try:
            funding_1h = float(ctx.get("funding") or 0.0)
            mark_px = float(ctx.get("markPx") or 0.0)
            oracle_px = float(ctx.get("oraclePx") or mark_px or 0.0)
            oi_coins = float(ctx.get("openInterest") or 0.0)
            day_vol_usd = float(ctx.get("dayNtlVlm") or 0.0)
        except (TypeError, ValueError):
            continue
        oi_usd = round(oi_coins * mark_px, 2) if mark_px > 0 else 0.0
        basis_bps = round(((mark_px / oracle_px) - 1.0) * 10000.0, 2) if oracle_px > 0 else 0.0
        # Hyperliquid funding is hourly -> annualize by 24 * 365 * 100
        funding_ann_pct = round(funding_1h * 24.0 * 365.0 * 100.0, 2)
        out[sym] = {
            "venue": "hyperliquid",
            "mark_px": mark_px,
            "oracle_px": oracle_px,
            "funding_1h_pct": round(funding_1h * 100.0, 5),
            "funding_ann_pct": funding_ann_pct,
            "open_interest_usd": oi_usd,
            "day_perp_vol_usd": round(day_vol_usd, 2),
            "oi_to_vol_ratio": round(oi_usd / day_vol_usd, 3) if day_vol_usd > 0 else None,
            "basis_bps": basis_bps,
        }
    return out


class CryptoFreeIngestor:
    """Fetches 24/7 crypto spot bars, perps funding, TVL/stablecoins, tokenomics & Deribit vol."""

    HEADERS = {"User-Agent": "BudFoxCapital/1.0"}

    def __init__(self, db: Database) -> None:
        self._db = db

    def backfill_spot_bars(self, period: str = "5y") -> dict[str, int]:
        """Downloads daily 24/7 spot OHLCV via yfinance (`BTC-USD`, `ETH-USD`, ...) into market_bars_1m."""
        import yfinance as yf

        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT id, ticker, metadata
                FROM companies
                WHERE is_active AND sector = 'Crypto'
                ORDER BY id ASC
                """
            ).fetchall()
        if not targets:
            return {"tickers": 0, "bars": 0}

        yf_map: dict[str, int] = {}
        for r in targets:
            meta = r["metadata"] if isinstance(r["metadata"], dict) else {}
            yf_sym = str(meta.get("yf_symbol") or f"{r['ticker']}-USD")
            yf_map[yf_sym] = int(r["id"])

        symbols = list(yf_map.keys())
        df = yf.download(
            tickers=symbols,
            period=period,
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
        if df is None or df.empty:
            return {"tickers": 0, "bars": 0}

        total_bars = 0
        updated = 0
        with self._db.connection() as conn:
            for yf_sym, cid in yf_map.items():
                try:
                    sub = df[yf_sym] if len(symbols) > 1 else df
                    sub = sub.dropna(subset=["Close"])
                    if sub.empty:
                        continue
                except Exception:  # noqa: BLE001
                    continue

                rows = []
                recent_dv: list[float] = []
                for ts_idx, r in sub.iterrows():
                    o = float(r["Open"])
                    h = float(r["High"])
                    lo = float(r["Low"])
                    c = float(r["Close"])
                    v = max(0, int(r["Volume"]) if r["Volume"] == r["Volume"] else 0)
                    ts_dt = ts_idx.to_pydatetime()
                    if ts_dt.tzinfo is None:
                        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
                    rows.append((cid, ts_dt, o, h, lo, c, v, None))
                    recent_dv.append(c * v)

                if rows:
                    with conn.cursor() as cur:
                        cur.executemany(
                            """
                            INSERT INTO market_bars_1m (company_id, ts, open, high, low, close, volume, vwap)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT (company_id, ts) DO UPDATE
                            SET open = EXCLUDED.open, high = EXCLUDED.high, low = EXCLUDED.low,
                                close = EXCLUDED.close, volume = EXCLUDED.volume
                            """,
                            rows,
                        )
                    adv20 = int(sum(recent_dv[-20:]) / max(1, len(recent_dv[-20:])))
                    if adv20 > 0:
                        conn.execute("UPDATE companies SET adv_usd_20d = %s WHERE id = %s", (adv20, cid))
                    total_bars += len(rows)
                    updated += 1
            conn.commit()
        return {"tickers": updated, "bars": total_bars}

    def ingest_crypto_intelligence(self) -> dict[str, Any]:
        """Pulls live Hyperliquid perps, CoinGecko tokenomics, DeFiLlama TVL/stablecoins & Deribit vol."""
        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT id, ticker, name, metadata
                FROM companies
                WHERE is_active AND sector = 'Crypto'
                ORDER BY id ASC
                """
            ).fetchall()
        if not targets:
            return {"tokens": 0, "snapshots": 0}

        now_iso = datetime.now(timezone.utc).isoformat()
        hl_map: dict[str, dict[str, Any]] = {}
        cg_map: dict[str, dict[str, Any]] = {}
        chain_tvl: dict[str, float] = {}
        stable_summary: dict[str, Any] = {}
        deribit_map: dict[str, dict[str, Any]] = {}

        with httpx.Client(headers=self.HEADERS, timeout=20.0) as client:
            # 1. Hyperliquid Perps, Funding & Open Interest (1 batch request for all tokens!)
            try:
                r = client.post("https://api.hyperliquid.xyz/info", json={"type": "metaAndAssetCtxs"})
                r.raise_for_status()
                hl_map = parse_hyperliquid_perps(r.json())
            except Exception as exc:  # noqa: BLE001
                log.warning("Hyperliquid perps fetch skipped: %s", exc)

            # 2. CoinGecko Markets & Tokenomics (1 batch request for all 30 tokens!)
            cg_ids = [
                str((t["metadata"] or {}).get("coingecko_id") or "")
                for t in targets
                if isinstance(t["metadata"], dict) and t["metadata"].get("coingecko_id")
            ]
            if cg_ids:
                try:
                    r = client.get(
                        "https://api.coingecko.com/api/v3/coins/markets",
                        params={
                            "vs_currency": "usd",
                            "ids": ",".join(cg_ids),
                            "price_change_percentage": "24h,7d,30d",
                            "per_page": 100,
                            "page": 1,
                        },
                    )
                    r.raise_for_status()
                    for item in r.json():
                        if isinstance(item, dict) and item.get("id"):
                            cg_map[str(item["id"])] = item
                except Exception as exc:  # noqa: BLE001
                    log.warning("CoinGecko markets fetch skipped: %s", exc)

            # 3. DeFiLlama Chain TVLs
            try:
                r = client.get("https://api.llama.fi/v2/chains")
                r.raise_for_status()
                for ch in r.json():
                    if isinstance(ch, dict) and ch.get("name") and ch.get("tvl") is not None:
                        chain_tvl[str(ch["name"]).lower()] = round(float(ch["tvl"]), 2)
            except Exception as exc:  # noqa: BLE001
                log.warning("DeFiLlama chains fetch skipped: %s", exc)

            # 4. DeFiLlama Global Stablecoin M2 Liquidity
            try:
                r = client.get("https://stablecoins.llama.fi/stablecoins", params={"includePrices": "false"})
                r.raise_for_status()
                assets = r.json().get("peggedAssets") or []
                total_m2 = 0.0
                total_m2_prev_week = 0.0
                usdt_val = 0.0
                usdc_val = 0.0
                for a in assets[:25]:
                    cur = float(((a.get("circulating") or {}).get("peggedUSD")) or 0.0)
                    pw = float(((a.get("circulatingPrevWeek") or {}).get("peggedUSD")) or cur)
                    total_m2 += cur
                    total_m2_prev_week += pw
                    sym = str(a.get("symbol") or "").upper()
                    if sym == "USDT":
                        usdt_val = cur
                    elif sym == "USDC":
                        usdc_val = cur
                stable_summary = {
                    "stablecoin_m2_usd": round(total_m2, 2),
                    "stablecoin_m2_7d_change_usd": round(total_m2 - total_m2_prev_week, 2),
                    "stablecoin_m2_7d_change_pct": round(((total_m2 / total_m2_prev_week) - 1.0) * 100.0, 2) if total_m2_prev_week > 0 else 0.0,
                    "usdt_supply_usd": round(usdt_val, 2),
                    "usdc_supply_usd": round(usdc_val, 2),
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("DeFiLlama stablecoins fetch skipped: %s", exc)

            # 5. Deribit Live Options Surface (BTC & ETH)
            for cur_code in ("BTC", "ETH"):
                try:
                    r = client.get(
                        "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
                        params={"currency": cur_code, "kind": "option"},
                    )
                    r.raise_for_status()
                    deribit_map[cur_code] = summarize_deribit_options(r.json().get("result") or [])
                except Exception as exc:  # noqa: BLE001
                    log.warning("Deribit %s options fetch skipped: %s", cur_code, exc)

        # Pull Spot BTC/ETH ETF tape summary from our own TimescaleDB (`IBIT`, `FBTC`, `ETHA`)
        etf_flows: dict[str, Any] = {}
        with self._db.connection() as conn:
            for etf_sym in ("IBIT", "FBTC", "ETHA"):
                bars = conn.execute(
                    """
                    SELECT b.close::float8 AS close, b.volume
                    FROM market_bars_1m b
                    JOIN companies c ON c.id = b.company_id
                    WHERE c.ticker = %s
                    ORDER BY b.ts DESC LIMIT 22
                    """,
                    (etf_sym,),
                ).fetchall()
                if len(bars) >= 2:
                    latest_c = float(bars[0]["close"])
                    c5 = float(bars[min(5, len(bars) - 1)]["close"])
                    c20 = float(bars[-1]["close"])
                    dv20 = sum(float(x["close"]) * int(x["volume"] or 0) for x in bars) / len(bars)
                    etf_flows[etf_sym] = {
                        "close": round(latest_c, 2),
                        "ret_5d_pct": round(((latest_c / c5) - 1.0) * 100.0, 2) if c5 > 0 else None,
                        "ret_20d_pct": round(((latest_c / c20) - 1.0) * 100.0, 2) if c20 > 0 else None,
                        "avg_20d_dollar_vol_usd": round(dv20, 2),
                    }

        # Save global crypto macro/liquidity receipt
        global_payload = {
            "as_of_utc": now_iso,
            "stablecoin_liquidity": stable_summary,
            "spot_etf_flows": etf_flows,
            "deribit_vol_surface": deribit_map,
        }
        self._db.save_evidence_snapshot(
            company_id=None,
            source_vendor="crypto_free",
            snapshot_kind="crypto_macro_liquidity",
            payload=global_payload,
        )

        # Save per-token intelligence receipt + update market cap / ADV
        snaps = 0
        for t in targets:
            cid = int(t["id"])
            sym = str(t["ticker"])
            meta = t["metadata"] if isinstance(t["metadata"], dict) else {}
            cg_id = str(meta.get("coingecko_id") or "")
            hl_sym = str(meta.get("hl_symbol") or sym).upper()
            llama_ch = str(meta.get("llama_chain") or "").lower()
            deribit_cur = str(meta.get("deribit_currency") or "").upper()

            cg = cg_map.get(cg_id, {})
            mcap = float(cg.get("market_cap") or 0.0) or None
            fdv = float(cg.get("fully_diluted_valuation") or 0.0) or None
            circ = float(cg.get("circulating_supply") or 0.0) or None
            tot_sup = float(cg.get("total_supply") or cg.get("max_supply") or 0.0) or None
            vol_24h = float(cg.get("total_volume") or 0.0) or None

            tokenomics = {
                "price_usd": cg.get("current_price"),
                "market_cap_usd": mcap,
                "fdv_usd": fdv,
                "fdv_to_mcap_ratio": round(fdv / mcap, 2) if (fdv and mcap and mcap > 0) else None,
                "pct_supply_circulating": round(100.0 * circ / tot_sup, 1) if (circ and tot_sup and tot_sup > 0) else None,
                "volume_24h_usd": vol_24h,
                "vol_to_mcap_pct": round(100.0 * vol_24h / mcap, 2) if (vol_24h and mcap and mcap > 0) else None,
                "ath_usd": cg.get("ath"),
                "pct_from_ath": round(float(cg["ath_change_percentage"]), 1) if cg.get("ath_change_percentage") is not None else None,
                "ret_24h_pct": round(float(cg["price_change_percentage_24h"]), 2) if cg.get("price_change_percentage_24h") is not None else None,
                "ret_7d_pct": round(float(cg["price_change_percentage_7d_in_currency"]), 2) if cg.get("price_change_percentage_7d_in_currency") is not None else None,
                "ret_30d_pct": round(float(cg["price_change_percentage_30d_in_currency"]), 2) if cg.get("price_change_percentage_30d_in_currency") is not None else None,
            }

            perps = hl_map.get(hl_sym)
            onchain = {
                "chain_name": meta.get("llama_chain"),
                "chain_tvl_usd": chain_tvl.get(llama_ch) if llama_ch else None,
                "mcap_to_tvl_ratio": round(mcap / chain_tvl[llama_ch], 2) if (mcap and llama_ch and chain_tvl.get(llama_ch, 0) > 0) else None,
                "global_stablecoin_m2": stable_summary,
            }
            vol_surface = deribit_map.get(deribit_cur) or deribit_map.get("BTC")

            payload = {
                "ticker": sym,
                "as_of_utc": now_iso,
                "tokenomics": tokenomics,
                "perps_funding": perps,
                "onchain_tvl": onchain,
                "deribit_options": vol_surface,
                "spot_etf_flows": etf_flows,
            }
            self._db.save_evidence_snapshot(
                company_id=cid,
                source_vendor="crypto_free",
                snapshot_kind="crypto_market_intel",
                payload=payload,
            )
            snaps += 1

            with self._db.connection() as conn:
                if mcap:
                    conn.execute("UPDATE companies SET market_cap_usd = %s WHERE id = %s", (int(mcap), cid))
                if vol_24h:
                    conn.execute("UPDATE companies SET adv_usd_20d = COALESCE(adv_usd_20d, %s) WHERE id = %s", (int(vol_24h), cid))
                conn.commit()

        return {
            "tokens": len(targets),
            "snapshots": snaps,
            "hyperliquid_symbols": len(hl_map),
            "coingecko_matched": len(cg_map),
            "defillama_chains": len(chain_tvl),
            "deribit_currencies": list(deribit_map.keys()),
        }
