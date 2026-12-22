"""Daily Options Surface Compression: IV30, Term Slope, 25D Skew, IV Rank & UOA Radar.

Aggregates raw rows in `options_chain_snapshots` into compact daily analytics in
`options_surface_daily`, building a proprietary historical IV-Rank and Unusual Options
Activity (UOA) database automatically every trading day.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ingest.options_surface")


def summarize_chain_surface(contracts: list[dict[str, Any]], trade_date: date) -> dict[str, Any] | None:
    """Computes IV30, IV60, term slope, skew, P/C ratio, and UOA from one symbol's option chain."""
    if not contracts:
        return None

    spots = [float(c["underlying_px"]) for c in contracts if c.get("underlying_px") and float(c["underlying_px"]) > 0]
    if not spots:
        return None
    spot = sorted(spots)[len(spots) // 2]

    iv30_vals: list[float] = []
    iv60_vals: list[float] = []
    put_otm_ivs: list[float] = []
    call_otm_ivs: list[float] = []

    call_vol = put_vol = call_oi = put_oi = 0
    unusual: list[dict[str, Any]] = []

    for c in contracts:
        right = str(c.get("option_right") or "").upper()
        strike = float(c.get("strike") or 0)
        iv = float(c["iv"]) if c.get("iv") is not None else None
        vol = int(c.get("volume") or 0)
        oi = int(c.get("open_interest") or 0)
        exp = c.get("expiry_date")
        if isinstance(exp, str):
            try:
                exp = date.fromisoformat(exp[:10])
            except ValueError:
                exp = None
        dte = (exp - trade_date).days if exp else None

        if right.startswith("C"):
            call_vol += vol
            call_oi += oi
        elif right.startswith("P"):
            put_vol += vol
            put_oi += oi

        if iv is not None and 0.03 <= iv <= 4.0 and strike > 0 and dte is not None:
            moneyness = strike / spot
            if 12 <= dte <= 50 and 0.92 <= moneyness <= 1.08:
                iv30_vals.append(iv)
            elif 51 <= dte <= 120 and 0.90 <= moneyness <= 1.10:
                iv60_vals.append(iv)

            if 15 <= dte <= 65:
                if right.startswith("P") and 0.85 <= moneyness <= 0.95:
                    put_otm_ivs.append(iv)
                elif right.startswith("C") and 1.05 <= moneyness <= 1.15:
                    call_otm_ivs.append(iv)

        # Unusual Options Activity (UOA): volume >= 200 and Vol/OI >= 1.25
        if vol >= 200 and dte is not None and dte >= 1:
            vol_oi = vol / max(oi, 1)
            if vol_oi >= 1.25:
                mid = None
                bid = float(c["bid"]) if c.get("bid") is not None else 0.0
                ask = float(c["ask"]) if c.get("ask") is not None else 0.0
                if bid > 0 and ask > 0:
                    mid = (bid + ask) / 2.0
                elif c.get("last_price"):
                    mid = float(c["last_price"])
                notional = round(vol * (mid or 0.0) * 100.0, 0)
                unusual.append(
                    {
                        "contract": c.get("contract_symbol") or "",
                        "expiry": str(exp),
                        "right": "CALL" if right.startswith("C") else "PUT",
                        "strike": strike,
                        "volume": vol,
                        "oi": oi,
                        "vol_oi_ratio": round(vol_oi, 2),
                        "iv": round(iv, 3) if iv is not None else None,
                        "est_premium_usd": notional,
                    }
                )

    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        return round(s[len(s) // 2], 4)

    iv30 = _median(iv30_vals)
    iv60 = _median(iv60_vals)
    term_slope = round(iv30 - iv60, 4) if (iv30 is not None and iv60 is not None) else None
    p_skew = _median(put_otm_ivs)
    c_skew = _median(call_otm_ivs)
    skew_25d = round(p_skew - c_skew, 4) if (p_skew is not None and c_skew is not None) else None

    pc_ratio = round(put_vol / call_vol, 3) if call_vol > 0 else (round(put_oi / call_oi, 3) if call_oi > 0 else None)

    unusual.sort(key=lambda x: (x["est_premium_usd"], x["vol_oi_ratio"]), reverse=True)
    top_uoa = unusual[:4]
    uoa_score = 0.0
    if top_uoa:
        max_ratio = max(u["vol_oi_ratio"] for u in top_uoa)
        tot_prem = sum(u["est_premium_usd"] for u in top_uoa)
        uoa_score = min(100.0, round(min(45.0, max_ratio * 8.0) + min(45.0, (tot_prem / 250_000.0) * 15.0) + len(top_uoa) * 2.5, 1))

    return {
        "spot_price": round(spot, 4),
        "iv30": iv30,
        "iv60": iv60,
        "term_slope": term_slope,
        "skew_25d": skew_25d,
        "total_call_vol": call_vol,
        "total_put_vol": put_vol,
        "total_call_oi": call_oi,
        "total_put_oi": put_oi,
        "put_call_vol_ratio": pc_ratio,
        "uoa_score": uoa_score,
        "unusual_contracts_json": top_uoa,
    }


def compute_iv_rank(current_iv: float | None, history_ivs: list[float]) -> float | None:
    """Computes 0-100 IV Rank from trailing historical IV30 observations (requires >= 5 days)."""
    vals = [float(v) for v in history_ivs if v is not None and v > 0]
    if current_iv is None or len(vals) < 5:
        return None
    lo, hi = min(vals), max(vals)
    if hi - lo <= 1e-6:
        return 50.0
    return round(max(0.0, min(100.0, ((float(current_iv) - lo) / (hi - lo)) * 100.0)), 2)


def build_daily_options_surface(db: Database, *, lookback_hours: int = 72) -> dict[str, int]:
    """Compresses recent `options_chain_snapshots` into `options_surface_daily` with IV Rank."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT company_id, ts::date AS trade_date, contract_symbol, expiry_date,
                   strike::float8 AS strike, option_right, bid::float8 AS bid,
                   ask::float8 AS ask, last_price::float8 AS last_price,
                   volume, open_interest, iv::float8 AS iv,
                   underlying_px::float8 AS underlying_px
            FROM options_chain_snapshots
            WHERE ts >= now() - (%s || ' hours')::interval
            """,
            (int(lookback_hours),),
        ).fetchall()

    grouped: dict[tuple[int, date], list[dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault((r["company_id"], r["trade_date"]), []).append(dict(r))

    saved = 0
    uoa_alerts = 0
    for (cid, tdate), contracts in grouped.items():
        summary = summarize_chain_surface(contracts, tdate)
        if not summary:
            continue

        with db.connection() as conn:
            hist = conn.execute(
                """
                SELECT iv30::float8 AS iv30
                FROM options_surface_daily
                WHERE company_id = %s
                  AND trade_date >= %s - INTERVAL '365 days'
                  AND trade_date <= %s
                  AND iv30 IS NOT NULL
                """,
                (cid, tdate, tdate),
            ).fetchall()
            hist_ivs = [r["iv30"] for r in hist]
            if summary["iv30"] is not None:
                hist_ivs.append(summary["iv30"])
            iv_rank = compute_iv_rank(summary["iv30"], hist_ivs)

            conn.execute(
                """
                INSERT INTO options_surface_daily (
                    company_id, trade_date, spot_price, iv30, iv60, term_slope, skew_25d,
                    iv_rank_252d, total_call_vol, total_put_vol, total_call_oi, total_put_oi,
                    put_call_vol_ratio, uoa_score, unusual_contracts_json, updated_at
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,now()
                )
                ON CONFLICT (company_id, trade_date) DO UPDATE SET
                    spot_price = EXCLUDED.spot_price,
                    iv30 = EXCLUDED.iv30,
                    iv60 = EXCLUDED.iv60,
                    term_slope = EXCLUDED.term_slope,
                    skew_25d = EXCLUDED.skew_25d,
                    iv_rank_252d = COALESCE(EXCLUDED.iv_rank_252d, options_surface_daily.iv_rank_252d),
                    total_call_vol = EXCLUDED.total_call_vol,
                    total_put_vol = EXCLUDED.total_put_vol,
                    total_call_oi = EXCLUDED.total_call_oi,
                    total_put_oi = EXCLUDED.total_put_oi,
                    put_call_vol_ratio = EXCLUDED.put_call_vol_ratio,
                    uoa_score = EXCLUDED.uoa_score,
                    unusual_contracts_json = EXCLUDED.unusual_contracts_json,
                    updated_at = now()
                """,
                (
                    cid,
                    tdate,
                    summary["spot_price"],
                    summary["iv30"],
                    summary["iv60"],
                    summary["term_slope"],
                    summary["skew_25d"],
                    iv_rank,
                    summary["total_call_vol"],
                    summary["total_put_vol"],
                    summary["total_call_oi"],
                    summary["total_put_oi"],
                    summary["put_call_vol_ratio"],
                    summary["uoa_score"],
                    json.dumps(summary["unusual_contracts_json"]),
                ),
            )
            conn.commit()
        saved += 1
        if summary["uoa_score"] >= 35.0:
            uoa_alerts += 1

    return {"surfaces_saved": saved, "uoa_flagged": uoa_alerts}
