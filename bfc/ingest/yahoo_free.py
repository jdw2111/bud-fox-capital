"""FREE Starter Market Data & Options Chain Ingestor (Yahoo Finance via yfinance).

Populates `market_bars_1m` (daily/intraday OHLCV), `companies.adv_usd_20d`,
`companies.market_cap_usd`, and `options_chain_snapshots` (strikes, bid/ask,
volume, OI, IV) immediately at $0 cost before upgrading to Massive + ThetaData.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ingest.yahoo")


def _safe_float(v: Any) -> float | None:
    try:
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        f = float(v)
        return default if (math.isnan(f) or math.isinf(f)) else int(f)
    except (TypeError, ValueError):
        return default


class YahooFreeIngestor:
    """Zero-cost starter market & options chain backfill via yfinance."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def backfill_daily_bars_and_adv(self, limit: int = 150, period: str = "3mo") -> dict[str, int]:
        """Batch-downloads recent daily OHLCV bars and computes 20-day ADV ($)."""
        import yfinance as yf

        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT id, ticker FROM companies
                WHERE is_active AND COALESCE(sector, '') <> 'Crypto'
                ORDER BY (adv_usd_20d IS NULL) DESC, id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()

        if not targets:
            return {"tickers": 0, "bars": 0}

        ticker_to_id = {r["ticker"]: r["id"] for r in targets}
        symbols = list(ticker_to_id.keys())
        total_bars = 0
        updated_tickers = 0

        # Download in polite chunks of 50 symbols
        for i in range(0, len(symbols), 50):
            chunk = symbols[i : i + 50]
            df = yf.download(
                tickers=chunk,
                period=period,
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
            )
            if df is None or df.empty:
                continue

            with self._db.connection() as conn:
                for sym in chunk:
                    cid = ticker_to_id[sym]
                    try:
                        sub = df[sym] if len(chunk) > 1 else df
                    except KeyError:
                        continue
                    sub = sub.dropna(subset=["Close"])
                    if sub.empty:
                        continue

                    bar_rows: list[tuple[Any, ...]] = []
                    dollar_vols: list[float] = []
                    for ts, row in sub.iterrows():
                        o = _safe_float(row.get("Open"))
                        h = _safe_float(row.get("High"))
                        lo = _safe_float(row.get("Low"))
                        c = _safe_float(row.get("Close"))
                        vol = _safe_int(row.get("Volume"))
                        if o is None or h is None or lo is None or c is None:
                            continue
                        dt = ts.to_pydatetime()
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        bar_rows.append((dt, cid, o, h, lo, c, vol, c))
                        dollar_vols.append(c * vol)

                    if bar_rows:
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO market_bars_1m (ts, company_id, open, high, low, close, volume, vwap)
                                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (company_id, ts) DO NOTHING
                                """,
                                bar_rows,
                            )
                        adv20 = int(sum(dollar_vols[-20:]) / max(1, len(dollar_vols[-20:])))
                        conn.execute(
                            "UPDATE companies SET adv_usd_20d = %s WHERE id = %s",
                            (adv20, cid),
                        )
                        total_bars += len(bar_rows)
                        updated_tickers += 1
                conn.commit()
            time.sleep(0.5)

        return {"tickers": updated_tickers, "bars": total_bars}

    @staticmethod
    def _pick_target_expiries(raw_expiries: list[str], max_expiries: int = 6) -> list[str]:
        """Selects balanced expiries spanning near-term (5-24D), swing (25-65D), quarterly (75-135D), 6M (145-245D) & LEAPS (260-550D)."""
        if not raw_expiries:
            return []
        today = datetime.now(timezone.utc).date()
        parsed: list[tuple[int, str]] = []
        for s in raw_expiries:
            try:
                d = datetime.strptime(s[:10], "%Y-%m-%d").date()
                dte = (d - today).days
                if dte >= 1:
                    parsed.append((dte, s))
            except ValueError:
                continue
        if not parsed:
            return raw_expiries[:max_expiries]

        picked: list[str] = []

        def _pick_closest(lo: int, hi: int, target: int) -> None:
            if len(picked) >= max_expiries:
                return
            cands = [(abs(dte - target), dte, s) for dte, s in parsed if lo <= dte <= hi and s not in picked]
            if cands:
                cands.sort()
                picked.append(cands[0][2])

        # 1. Core 25-65D swing monthly (primary options trading horizon)
        _pick_closest(25, 65, 35)
        # 2. Near-term 5-24D (earliest weekly for immediate event vol / gamma walls / calendar front)
        near = [s for dte, s in parsed if 5 <= dte < 25 and s not in picked]
        if near and len(picked) < max_expiries:
            picked.append(near[0])
        # 3. Secondary 45-75D swing
        if max_expiries >= 5:
            _pick_closest(45, 75, 60)
        # 4. Quarterly 75-135D (back leg of calendars / collars)
        if max_expiries >= 4:
            _pick_closest(75, 135, 100)
        # 5. Semi-annual 145-245D (6M vertical / PMCC / collar)
        if max_expiries >= 5:
            _pick_closest(145, 245, 185)
        # 6. LEAPS 260-580D (1Y+ stock replacement / PMCC anchor)
        if max_expiries >= 6:
            _pick_closest(260, 580, 365)

        # Fill any remaining slots with closest unpicked valid expiries
        for _, s in parsed:
            if len(picked) >= max_expiries:
                break
            if s not in picked:
                picked.append(s)
        return sorted(picked)

    def snapshot_ticker_expiries(
        self,
        company_id: int,
        ticker: str,
        *,
        max_expiries: int = 6,
        min_dte_only: int | None = None,
    ) -> dict[str, int]:
        """Captures live options chain snapshots for a single ticker across near-term + longer-dated LEAPS expiries."""
        import yfinance as yf

        sym = ticker.strip().upper()
        tk = yf.Ticker(sym)
        raw_exps = list(tk.options or [])
        if not raw_exps:
            return {"expiries": 0, "contracts": 0}
        if min_dte_only is not None:
            today = datetime.now(timezone.utc).date()
            filtered = []
            for s in raw_exps:
                try:
                    dte = (datetime.strptime(s[:10], "%Y-%m-%d").date() - today).days
                    if dte >= min_dte_only:
                        filtered.append(s)
                except ValueError:
                    continue
            # Pick representative long-dated buckets (90D, 180D, 365D, 500D)
            parsed = []
            for s in filtered:
                dte = (datetime.strptime(s[:10], "%Y-%m-%d").date() - today).days
                parsed.append((dte, s))
            exps: list[str] = []
            for lo, hi, target in ((75, 135, 100), (145, 245, 185), (260, 440, 350), (441, 760, 540)):
                cands = [(abs(dte - target), s) for dte, s in parsed if lo <= dte <= hi and s not in exps]
                if cands:
                    cands.sort()
                    exps.append(cands[0][1])
            if not exps and parsed:
                exps = [s for _, s in parsed[:3]]
            exps = sorted(exps)[:max_expiries]
        else:
            exps = self._pick_target_expiries(raw_exps, max_expiries=max_expiries)

        if not exps:
            return {"expiries": 0, "contracts": 0}

        fast = getattr(tk, "fast_info", None)
        underlying_px = _safe_float(fast.get("lastPrice")) if fast else None
        now = datetime.now(timezone.utc)
        rows_to_insert: list[tuple[Any, ...]] = []
        for exp in exps:
            try:
                chain = tk.option_chain(exp)
            except Exception:  # noqa: BLE001
                continue
            for right, frame in (("C", chain.calls), ("P", chain.puts)):
                if frame is None or frame.empty:
                    continue
                for _, rec in frame.iterrows():
                    csym = str(rec.get("contractSymbol") or "").strip()
                    strike = _safe_float(rec.get("strike"))
                    if not csym or strike is None:
                        continue
                    rows_to_insert.append(
                        (
                            now,
                            company_id,
                            csym,
                            exp,
                            strike,
                            right,
                            _safe_float(rec.get("bid")),
                            _safe_float(rec.get("ask")),
                            _safe_float(rec.get("lastPrice")),
                            _safe_int(rec.get("volume")),
                            _safe_int(rec.get("openInterest")),
                            _safe_float(rec.get("impliedVolatility")),
                            None,
                            None,
                            None,
                            None,
                            underlying_px,
                        )
                    )

        if rows_to_insert:
            with self._db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO options_chain_snapshots (
                            ts, company_id, contract_symbol, expiry_date, strike, option_right,
                            bid, ask, last_price, volume, open_interest,
                            iv, delta, gamma, theta, vega, underlying_px
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (company_id, ts, contract_symbol) DO NOTHING
                        """,
                        rows_to_insert,
                    )
                conn.commit()
        return {"expiries": len(exps), "contracts": len(rows_to_insert)}

    def snapshot_options_chains(self, limit: int = 25, max_expiries: int = 6) -> dict[str, int]:
        """Captures live options chain snapshots (calls/puts, bid/ask, OI, vol, IV) across near-term, 30-60D & LEAPS."""
        import yfinance as yf

        with self._db.connection() as conn:
            targets = conn.execute(
                """
                SELECT id, ticker FROM companies
                WHERE is_active AND NOT is_etf AND COALESCE(sector, '') <> 'Crypto'
                ORDER BY COALESCE(adv_usd_20d, 0) DESC, id ASC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()

        now = datetime.now(timezone.utc)
        total_contracts = 0
        tickers_ok = 0

        for row in targets:
            cid = row["id"]
            sym = row["ticker"]
            try:
                tk = yf.Ticker(sym)
                exps = self._pick_target_expiries(list(tk.options or []), max_expiries=max_expiries)
                if not exps:
                    continue
                fast = getattr(tk, "fast_info", None)
                underlying_px = _safe_float(fast.get("lastPrice")) if fast else None
                mkt_cap = _safe_int(fast.get("marketCap"), 0) if fast else 0

                rows_to_insert: list[tuple[Any, ...]] = []
                for exp in exps:
                    chain = tk.option_chain(exp)
                    for right, frame in (("C", chain.calls), ("P", chain.puts)):
                        if frame is None or frame.empty:
                            continue
                        for _, rec in frame.iterrows():
                            csym = str(rec.get("contractSymbol") or "").strip()
                            strike = _safe_float(rec.get("strike"))
                            if not csym or strike is None:
                                continue
                            rows_to_insert.append(
                                (
                                    now,
                                    cid,
                                    csym,
                                    exp,
                                    strike,
                                    right,
                                    _safe_float(rec.get("bid")),
                                    _safe_float(rec.get("ask")),
                                    _safe_float(rec.get("lastPrice")),
                                    _safe_int(rec.get("volume")),
                                    _safe_int(rec.get("openInterest")),
                                    _safe_float(rec.get("impliedVolatility")),
                                    None,
                                    None,
                                    None,
                                    None,
                                    underlying_px,
                                )
                            )

                if rows_to_insert:
                    with self._db.connection() as conn:
                        if mkt_cap > 0:
                            conn.execute("UPDATE companies SET market_cap_usd = %s WHERE id = %s", (mkt_cap, cid))
                        with conn.cursor() as cur:
                            cur.executemany(
                                """
                                INSERT INTO options_chain_snapshots (
                                    ts, company_id, contract_symbol, expiry_date, strike, option_right,
                                    bid, ask, last_price, volume, open_interest,
                                    iv, delta, gamma, theta, vega, underlying_px
                                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (company_id, ts, contract_symbol) DO NOTHING
                                """,
                                rows_to_insert,
                            )
                        conn.commit()
                    self._db.save_evidence_snapshot(
                        company_id=cid,
                        source_vendor="yahoo_free",
                        snapshot_kind="option_chain",
                        payload={
                            "ticker": sym,
                            "expiries": exps,
                            "contracts": len(rows_to_insert),
                            "underlying_px": underlying_px,
                        },
                    )
                    total_contracts += len(rows_to_insert)
                    tickers_ok += 1
                time.sleep(0.35)
            except Exception as exc:  # noqa: BLE001
                log.warning("Yahoo options skip %s: %s", sym, exc)
                continue

        return {"tickers": tickers_ok, "contracts": total_contracts}
