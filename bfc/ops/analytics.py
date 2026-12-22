"""Side-by-Side Ticker Comparison, Portfolio P&L Attribution & Post-Catalyst Auto-Invalidation ($0 LLM).

Provides:
  1. `compare_tickers`: 2-4 ticker side-by-side comparison (Consensus, Desk-by-Desk diff,
     Fundamentals/Tokenomics, Normalized base-100 relative price chart, Pairwise return correlations).
  2. `compute_portfolio_attribution`: P&L, Win Rate & R-Multiple attribution across Model Portfolios
     by Sector, Direction (Long vs Short), Structure (Equities vs Spreads), and Contributing Desk.
  3. `run_post_catalyst_invalidation`: Expires stale pre-earnings / pre-clinical-readout verdicts
     after the catalyst date passes, scores directional post-catalyst drift, and optionally
     queues fresh Tier-2 re-analysis.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

from bfc.config import Settings
from bfc.db import Database


def compute_pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Computes Pearson correlation coefficient between two aligned return series."""
    n = min(len(xs), len(ys))
    if n < 15:
        return None
    ax = xs[-n:]
    by = ys[-n:]
    mx = sum(ax) / n
    my = sum(by) / n
    num = sum((a - mx) * (b - my) for a, b in zip(ax, by))
    dx = math.sqrt(sum((a - mx) ** 2 for a in ax))
    dy = math.sqrt(sum((b - my) ** 2 for b in by))
    if dx <= 1e-12 or dy <= 1e-12:
        return None
    r = num / (dx * dy)
    if not math.isfinite(r):
        return None
    return round(max(-1.0, min(1.0, r)), 3)


def aggregate_attribution_buckets(
    positions: Sequence[Mapping[str, Any]],
    key_fn,
) -> list[dict[str, Any]]:
    """Groups positions into attribution buckets computing trades, win rate, avg return, $ P&L, avg R."""
    buckets: dict[str, dict[str, Any]] = {}
    for p in positions:
        label = str(key_fn(p) or "Unknown")
        b = buckets.setdefault(
            label,
            {"label": label, "trades": 0, "open": 0, "wins": 0, "pnl_usd": 0.0, "ret_sum": 0.0, "r_sum": 0.0, "allocated_usd": 0.0},
        )
        is_open = str(p.get("status") or "open") == "open"
        pnl = float(p.get("unrealized_usd") or 0.0) if is_open else float(p.get("realized_usd") or 0.0)
        ret = float(p.get("unrealized_pct") or 0.0) if is_open else float(p.get("realized_pct") or 0.0)
        rm = float(p.get("r_multiple") or 0.0)
        alloc = float(p.get("allocated_usd") or 0.0)
        b["trades"] += 1
        if is_open:
            b["open"] += 1
        if pnl > 0:
            b["wins"] += 1
        b["pnl_usd"] += pnl
        b["ret_sum"] += ret
        b["r_sum"] += rm
        b["allocated_usd"] += alloc

    out: list[dict[str, Any]] = []
    for b in buckets.values():
        t = max(1, b["trades"])
        out.append(
            {
                "label": b["label"],
                "trades": b["trades"],
                "open": b["open"],
                "win_rate_pct": round(100.0 * b["wins"] / t, 1),
                "pnl_usd": round(b["pnl_usd"], 2),
                "avg_ret_pct": round(b["ret_sum"] / t, 2),
                "avg_r": round(b["r_sum"] / t, 2),
                "allocated_usd": round(b["allocated_usd"], 0),
            }
        )
    out.sort(key=lambda x: x["pnl_usd"], reverse=True)
    return out


def compare_tickers(
    db: Database,
    tickers: Sequence[str],
    *,
    user_handle: str = "bud",
    days: int = 180,
) -> dict[str, Any]:
    """Builds a side-by-side institutional comparison matrix across 2-4 tickers."""
    cleaned: list[str] = []
    for t in tickers:
        s = t.strip().upper()
        if s and s not in cleaned:
            cleaned.append(s)
    cleaned = cleaned[:4]
    if len(cleaned) < 2:
        raise ValueError("Provide at least 2 distinct tickers to compare (up to 4).")

    days_clamped = max(30, min(1825, int(days)))

    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        uid = u["id"] if u else None

        comps = conn.execute(
            """
            SELECT id, ticker, name, sector, industry, is_etf, market_cap_usd, adv_usd_20d
            FROM companies
            WHERE ticker = ANY(%s)
            ORDER BY array_position(%s::text[], ticker)
            """,
            (cleaned, cleaned),
        ).fetchall()
        if len(comps) < 2:
            found = [c["ticker"] for c in comps]
            raise ValueError(f"Need at least 2 valid tickers in universe (matched: {', '.join(found) or 'none'}).")

        cids = [int(c["id"]) for c in comps]
        cid_to_tkr = {int(c["id"]): str(c["ticker"]) for c in comps}

        # 1. Consensus per ticker
        cons_rows = conn.execute(
            """
            SELECT company_id, consensus_score::float8 AS consensus_score,
                   bullish_desks, bearish_desks, desks_reporting, qualifies_for_structuring
            FROM v_user_consensus_signals
            WHERE user_id = %s AND company_id = ANY(%s)
            """,
            (uid, cids),
        ).fetchall()
        cons_map = {int(r["company_id"]): dict(r) for r in cons_rows}

        # 2. Latest fresh desk verdicts across selected tickers
        v_rows = conn.execute(
            """
            SELECT v.company_id, v.desk_code, dr.name AS desk_name, dr.category,
                   v.stance, v.confidence::float8 AS confidence, v.summary
            FROM v_latest_fresh_verdicts v
            JOIN desk_registry dr ON dr.code = v.desk_code
            WHERE v.company_id = ANY(%s)
            ORDER BY dr.category, dr.code
            """,
            (cids,),
        ).fetchall()

        # 3. Latest enrichment or crypto_intel snapshots for valuation/tokenomics comparison
        snap_rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id) company_id, source_vendor, payload
            FROM evidence_snapshots
            WHERE company_id = ANY(%s)
              AND (
                  (source_vendor IN ('yahoo_free', 'yfinance_enrichment') AND snapshot_kind = 'fundamentals_short_news')
                  OR (source_vendor = 'crypto_free' AND snapshot_kind = 'crypto_market_intel')
              )
            ORDER BY company_id, as_of_ts DESC
            """,
            (cids,),
        ).fetchall()
        snap_map = {int(r["company_id"]): dict(r) for r in snap_rows}

        # 4. Next upcoming catalyst per ticker
        ev_rows = conn.execute(
            """
            SELECT DISTINCT ON (company_id) company_id, event_type, title, event_date
            FROM corporate_events
            WHERE company_id = ANY(%s) AND event_date >= CURRENT_DATE
            ORDER BY company_id, event_date ASC
            """,
            (cids,),
        ).fetchall()
        ev_map = {int(r["company_id"]): dict(r) for r in ev_rows}

        # 5. Daily closes for normalized performance chart + 52W stats + pairwise return correlation
        bar_rows = conn.execute(
            """
            SELECT company_id, ts::date AS d, close::float8 AS close, high::float8 AS high, low::float8 AS low
            FROM market_bars_1m
            WHERE company_id = ANY(%s)
              AND ts >= now() - make_interval(days => %s)
              AND close > 0
            ORDER BY company_id ASC, ts ASC
            """,
            (cids, max(380, days_clamped + 10)),
        ).fetchall()

    bars_by_cid: dict[int, list[dict[str, Any]]] = {cid: [] for cid in cids}
    for b in bar_rows:
        bars_by_cid[int(b["company_id"])].append(
            {"d": str(b["d"]), "c": float(b["close"]), "h": float(b["high"]), "l": float(b["low"])}
        )

    cutoff_date = (date.today() - timedelta(days=days_clamped)).isoformat()
    norm_series: dict[str, list[dict[str, Any]]] = {}
    daily_rets_by_tkr: dict[str, dict[str, float]] = {}
    cards: list[dict[str, Any]] = []

    for c in comps:
        cid = int(c["id"])
        tkr = str(c["ticker"])
        bars = bars_by_cid.get(cid, [])
        latest = bars[-1]["c"] if bars else None

        def _ret(n_bars: int) -> float | None:
            if len(bars) > n_bars and bars[-1 - n_bars]["c"] > 0:
                return round(((bars[-1]["c"] / bars[-1 - n_bars]["c"]) - 1.0) * 100.0, 2)
            return None

        bars_52w = bars[-252:] if len(bars) >= 2 else bars
        hi_52 = max((b["h"] for b in bars_52w), default=None)
        lo_52 = min((b["l"] for b in bars_52w), default=None)
        pos_52w = (
            round(100.0 * (latest - lo_52) / (hi_52 - lo_52), 1)
            if (latest is not None and hi_52 is not None and lo_52 is not None and hi_52 > lo_52)
            else None
        )

        # Normalized base-100 series within requested window
        win_bars = [b for b in bars if b["d"] >= cutoff_date]
        if win_bars and win_bars[0]["c"] > 0:
            base_px = win_bars[0]["c"]
            norm_series[tkr] = [{"d": b["d"], "v": round(100.0 * b["c"] / base_px, 2), "c": round(b["c"], 2)} for b in win_bars]
        else:
            norm_series[tkr] = []

        # Daily simple returns for pairwise correlation
        rmap: dict[str, float] = {}
        for i in range(1, len(bars)):
            p0 = bars[i - 1]["c"]
            if p0 > 0:
                rmap[bars[i]["d"]] = (bars[i]["c"] / p0) - 1.0
        daily_rets_by_tkr[tkr] = rmap

        # Extract key valuation or crypto metrics cleanly
        snap = snap_map.get(cid)
        metrics: dict[str, Any] = {}
        if snap and isinstance(snap.get("payload"), dict):
            pl = snap["payload"]
            if snap["source_vendor"] == "crypto_free":
                cg = pl.get("tokenomics") or pl
                hl = pl.get("perps_funding") or pl.get("perps_hyperliquid") or pl
                on = pl.get("onchain_tvl") or pl.get("onchain_defillama") or pl
                metrics = {
                    "asset_mode": "crypto",
                    "market_cap_usd": cg.get("market_cap_usd") or c["market_cap_usd"],
                    "fdv_to_mcap": cg.get("fdv_to_mcap_ratio") or cg.get("fdv_to_mcap"),
                    "circulating_pct": cg.get("pct_supply_circulating") or cg.get("circulating_pct"),
                    "ath_change_pct": cg.get("pct_from_ath") or cg.get("ath_change_pct"),
                    "funding_ann_pct": hl.get("funding_ann_pct"),
                    "open_interest_usd": hl.get("open_interest_usd"),
                    "chain_tvl_usd": on.get("chain_tvl_usd"),
                }
            else:
                val = pl.get("fundamentals_and_estimates") or pl.get("valuation") or pl
                si = pl.get("short_interest") or pl
                metrics = {
                    "asset_mode": "equity",
                    "market_cap_usd": val.get("market_cap_usd") or c["market_cap_usd"],
                    "trailing_pe": val.get("trailing_pe"),
                    "forward_pe": val.get("forward_pe"),
                    "ev_to_ebitda": val.get("ev_to_ebitda"),
                    "revenue_growth": val.get("revenue_growth"),
                    "gross_margins": val.get("gross_margins"),
                    "operating_margins": val.get("operating_margins"),
                    "free_cashflow": val.get("free_cashflow"),
                    "short_pct_float": si.get("short_pct_of_float") or si.get("short_pct_float"),
                    "target_mean_price": val.get("target_mean_price"),
                }

        con = cons_map.get(cid)
        ev = ev_map.get(cid)
        cards.append(
            {
                "ticker": tkr,
                "name": c["name"],
                "sector": c["sector"],
                "industry": c["industry"],
                "latest_close": round(latest, 4) if latest is not None else None,
                "ret_5d_pct": _ret(5),
                "ret_20d_pct": _ret(20),
                "ret_60d_pct": _ret(60),
                "pos_52w_pct": pos_52w,
                "high_52w": round(hi_52, 2) if hi_52 is not None else None,
                "low_52w": round(lo_52, 2) if lo_52 is not None else None,
                "adv_usd_20d": int(c["adv_usd_20d"] or 0),
                "consensus": con,
                "metrics": metrics,
                "next_catalyst": (
                    {"event_type": ev["event_type"], "title": ev["title"], "event_date": str(ev["event_date"])}
                    if ev
                    else None
                ),
            }
        )

    # Pairwise correlation matrix across selected tickers
    tkr_order = [c["ticker"] for c in cards]
    corr_matrix: dict[str, dict[str, float | None]] = {t: {} for t in tkr_order}
    for i, t1 in enumerate(tkr_order):
        for j, t2 in enumerate(tkr_order):
            if i == j:
                corr_matrix[t1][t2] = 1.0
            elif t2 in corr_matrix and t1 in corr_matrix[t2]:
                corr_matrix[t1][t2] = corr_matrix[t2][t1]
            else:
                r1, r2 = daily_rets_by_tkr[t1], daily_rets_by_tkr[t2]
                common = sorted(set(r1.keys()) & set(r2.keys()))
                corr_matrix[t1][t2] = compute_pearson_corr([r1[d] for d in common], [r2[d] for d in common])

    # Desk-by-Desk Diff Matrix
    desk_rows_map: dict[str, dict[str, Any]] = {}
    for v in v_rows:
        dc = str(v["desk_code"])
        entry = desk_rows_map.setdefault(
            dc,
            {"desk_code": dc, "desk_name": v["desk_name"], "category": v["category"], "by_ticker": {}},
        )
        tkr = cid_to_tkr[int(v["company_id"])]
        entry["by_ticker"][tkr] = {
            "stance": int(v["stance"]),
            "confidence": round(float(v["confidence"]), 2),
            "summary": str(v["summary"] or "")[:240],
        }

    desk_matrix = list(desk_rows_map.values())
    for row in desk_matrix:
        stances = [v["stance"] for v in row["by_ticker"].values()]
        row["diverges"] = len(stances) >= 2 and (max(stances) - min(stances) >= 2)
    desk_matrix.sort(key=lambda r: (not r["diverges"], r["category"], r["desk_name"]))

    return {
        "tickers": tkr_order,
        "days": days_clamped,
        "cards": cards,
        "normalized_series": norm_series,
        "correlation_matrix": corr_matrix,
        "desk_matrix": desk_matrix,
    }


def compute_portfolio_attribution(
    db: Database,
    *,
    portfolio_code: str | None = None,
) -> dict[str, Any]:
    """Computes P&L, Win Rate & R-Multiple attribution by Sector, Direction, Structure, and Desk."""
    with db.connection() as conn:
        if portfolio_code:
            pos_rows = conn.execute(
                """
                SELECT p.id, p.company_id, p.ticker, p.sector, p.direction, p.structure_kind,
                       p.status, p.allocated_usd::float8 AS allocated_usd,
                       p.unrealized_usd::float8 AS unrealized_usd,
                       p.realized_usd::float8 AS realized_usd,
                       p.unrealized_pct::float8 AS unrealized_pct,
                       p.realized_pct::float8 AS realized_pct,
                       p.r_multiple::float8 AS r_multiple,
                       p.opened_at, mp.code AS model_code, mp.name AS model_name
                FROM model_portfolio_positions p
                JOIN model_portfolios mp ON mp.id = p.portfolio_id
                WHERE mp.code = %s
                ORDER BY p.opened_at DESC
                """,
                (portfolio_code,),
            ).fetchall()
        else:
            pos_rows = conn.execute(
                """
                SELECT p.id, p.company_id, p.ticker, p.sector, p.direction, p.structure_kind,
                       p.status, p.allocated_usd::float8 AS allocated_usd,
                       p.unrealized_usd::float8 AS unrealized_usd,
                       p.realized_usd::float8 AS realized_usd,
                       p.unrealized_pct::float8 AS unrealized_pct,
                       p.realized_pct::float8 AS realized_pct,
                       p.r_multiple::float8 AS r_multiple,
                       p.opened_at, mp.code AS model_code, mp.name AS model_name
                FROM model_portfolio_positions p
                JOIN model_portfolios mp ON mp.id = p.portfolio_id
                WHERE mp.is_active = true
                ORDER BY p.opened_at DESC
                """
            ).fetchall()

        positions = [dict(r) for r in pos_rows]
        cids = sorted({int(p["company_id"]) for p in positions})

        # Map each company to the desks that aligned with its direction
        desk_contrib_rows: list[dict[str, Any]] = []
        if cids:
            v_rows = conn.execute(
                """
                SELECT v.company_id, v.desk_code, dr.name AS desk_name, v.stance
                FROM v_latest_fresh_verdicts v
                JOIN desk_registry dr ON dr.code = v.desk_code
                WHERE v.company_id = ANY(%s)
                """,
                (cids,),
            ).fetchall()
            verdicts_by_cid: dict[int, list[dict[str, Any]]] = {}
            for vr in v_rows:
                verdicts_by_cid.setdefault(int(vr["company_id"]), []).append(dict(vr))

            for p in positions:
                want_sign = 1 if p["direction"] == "bullish" else -1
                for vr in verdicts_by_cid.get(int(p["company_id"]), []):
                    st = int(vr["stance"])
                    if (want_sign > 0 and st > 0) or (want_sign < 0 and st < 0):
                        desk_contrib_rows.append({**p, "desk_label": vr["desk_name"]})

    by_sector = aggregate_attribution_buckets(positions, lambda p: p.get("sector") or "Unknown")
    by_direction = aggregate_attribution_buckets(
        positions, lambda p: "Long / Bullish" if p.get("direction") == "bullish" else "Short / Bearish"
    )
    by_structure = aggregate_attribution_buckets(
        positions,
        lambda p: (
            "Call Spreads"
            if p.get("structure_kind") == "call_spread"
            else "Put Spreads"
            if p.get("structure_kind") == "put_spread"
            else "Equities / Spot"
        ),
    )
    by_model = aggregate_attribution_buckets(positions, lambda p: p.get("model_name") or p.get("model_code"))
    by_desk = aggregate_attribution_buckets(desk_contrib_rows, lambda p: p.get("desk_label"))

    def _pnl(p: Mapping[str, Any]) -> float:
        return float(p.get("unrealized_usd") or 0.0) if p.get("status") == "open" else float(p.get("realized_usd") or 0.0)

    def _ret(p: Mapping[str, Any]) -> float:
        return float(p.get("unrealized_pct") or 0.0) if p.get("status") == "open" else float(p.get("realized_pct") or 0.0)

    ranked = sorted(positions, key=_pnl, reverse=True)
    top_winners = [
        {
            "ticker": p["ticker"],
            "model_code": p["model_code"],
            "direction": p["direction"],
            "structure_kind": p["structure_kind"],
            "pnl_usd": round(_pnl(p), 2),
            "ret_pct": round(_ret(p), 2),
            "r_multiple": round(float(p.get("r_multiple") or 0.0), 2),
        }
        for p in ranked[:5]
    ]
    top_detractors = [
        {
            "ticker": p["ticker"],
            "model_code": p["model_code"],
            "direction": p["direction"],
            "structure_kind": p["structure_kind"],
            "pnl_usd": round(_pnl(p), 2),
            "ret_pct": round(_ret(p), 2),
            "r_multiple": round(float(p.get("r_multiple") or 0.0), 2),
        }
        for p in reversed(ranked[-5:])
    ]

    total_pnl = round(sum(_pnl(p) for p in positions), 2)
    total_wins = sum(1 for p in positions if _pnl(p) > 0)
    return {
        "scope": portfolio_code or "all_active_models",
        "summary": {
            "total_positions": len(positions),
            "open_positions": sum(1 for p in positions if p.get("status") == "open"),
            "total_pnl_usd": total_pnl,
            "win_rate_pct": round(100.0 * total_wins / max(1, len(positions)), 1) if positions else None,
        },
        "by_sector": by_sector,
        "by_direction": by_direction,
        "by_structure": by_structure,
        "by_model": by_model,
        "by_desk": by_desk[:15],
        "top_winners": top_winners,
        "top_detractors": top_detractors,
    }


def run_post_catalyst_invalidation(
    db: Database,
    settings: Settings,
    *,
    lookback_days: int = 7,
    trigger_rescreen: bool = True,
    max_triggers: int = 5,
) -> dict[str, Any]:
    """Expires stale pre-catalyst verdicts after Earnings/Clinical Readouts and logs drift accuracy."""
    today = date.today()
    start_date = today - timedelta(days=max(1, lookback_days))
    end_date = today - timedelta(days=1)

    expired_total = 0
    events_processed = 0
    rescreens_spawned = 0
    records: list[dict[str, Any]] = []

    with db.connection() as conn:
        past_events = conn.execute(
            """
            SELECT ce.id AS event_id, ce.company_id, c.ticker, c.sector,
                   ce.event_type, ce.title, ce.event_date
            FROM corporate_events ce
            JOIN companies c ON c.id = ce.company_id
            WHERE ce.event_date BETWEEN %s AND %s
              AND ce.event_type IN ('earnings', 'clinical_readout', 'fda_pdufa', 'fda_adcomm', 's3_shelf')
              AND NOT EXISTS (
                  SELECT 1 FROM catalyst_invalidations ci
                  WHERE ci.company_id = ce.company_id
                    AND ci.event_type = ce.event_type
                    AND ci.event_date = ce.event_date
              )
            ORDER BY ce.event_date DESC, ce.id ASC
            """,
            (start_date, end_date),
        ).fetchall()

        for ev in past_events:
            cid = int(ev["company_id"])
            tkr = str(ev["ticker"])
            ev_date = ev["event_date"]

            # Pre-event consensus score from verdicts created strictly before the event
            pre_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       AVG((stance::float8 / 2.0) * confidence::float8) AS avg_score
                FROM desk_verdicts
                WHERE company_id = %s
                  AND as_of_ts < (%s::date + INTERVAL '1 day')
                  AND valid_until > now()
                """,
                (cid, ev_date),
            ).fetchone()
            stale_cnt = int(pre_row["cnt"] or 0) if pre_row else 0
            pre_score = round(float(pre_row["avg_score"]), 4) if (pre_row and pre_row["avg_score"] is not None) else None

            if stale_cnt == 0:
                continue

            # Compute post-catalyst drift return
            pre_bar = conn.execute(
                """
                SELECT close::float8 AS close FROM market_bars_1m
                WHERE company_id = %s AND ts::date <= %s
                ORDER BY ts DESC LIMIT 1
                """,
                (cid, ev_date),
            ).fetchone()
            post_bar = conn.execute(
                """
                SELECT close::float8 AS close FROM market_bars_1m
                WHERE company_id = %s AND ts::date > %s
                ORDER BY ts DESC LIMIT 1
                """,
                (cid, ev_date),
            ).fetchone()
            pre_px = float(pre_bar["close"]) if pre_bar else None
            post_px = float(post_bar["close"]) if post_bar else None
            drift_pct = round(((post_px / pre_px) - 1.0) * 100.0, 3) if (pre_px and post_px and pre_px > 0) else None
            dir_hit = (
                ((pre_score > 0 and drift_pct > 0) or (pre_score < 0 and drift_pct < 0))
                if (pre_score is not None and abs(pre_score) >= 0.05 and drift_pct is not None)
                else None
            )

            # Expire stale pre-catalyst verdicts immediately
            upd = conn.execute(
                """
                UPDATE desk_verdicts
                SET valid_until = now()
                WHERE company_id = %s
                  AND as_of_ts < (%s::date + INTERVAL '1 day')
                  AND valid_until > now()
                """,
                (cid, ev_date),
            )
            n_exp = int(upd.rowcount or 0)
            expired_total += n_exp
            events_processed += 1

            # Optionally queue fresh Tier-2 exploration for post-catalyst reassessment
            exp_id: int | None = None
            if trigger_rescreen and rescreens_spawned < max_triggers:
                has_open = conn.execute(
                    "SELECT 1 FROM explorations WHERE company_id = %s AND status IN ('open','running') LIMIT 1",
                    (cid,),
                ).fetchone()
                if not has_open:
                    erow = conn.execute(
                        """
                        INSERT INTO explorations (company_id, title, mandate, trigger_source, status, token_budget)
                        VALUES (%s, %s, %s, 'post_catalyst', 'open', %s)
                        RETURNING id
                        """,
                        (
                            cid,
                            f"{tkr} Post-{ev['event_type'].title()} Reassessment",
                            f"Re-evaluate {tkr} ({ev['sector']}) after {ev['event_type']} on {ev_date} (drift {drift_pct}%).",
                            settings.ticker_budget_tokens,
                        ),
                    ).fetchone()
                    if erow:
                        exp_id = int(erow["id"])
                        nrow = conn.execute(
                            """
                            INSERT INTO exploration_nodes (exploration_id, kind, state, origin, payload)
                            VALUES (%s, 'mandate', 'open', 'post_catalyst', %s::jsonb)
                            RETURNING id
                            """,
                            (exp_id, json.dumps({"ticker": tkr, "event_type": ev["event_type"], "event_date": str(ev_date)})),
                        ).fetchone()
                        if nrow:
                            conn.execute(
                                "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                (nrow["id"], cid),
                            )
                        rescreens_spawned += 1

            conn.execute(
                """
                INSERT INTO catalyst_invalidations (
                    company_id, ticker, event_id, event_type, event_title, event_date,
                    verdicts_expired, pre_event_consensus, pre_event_close, post_event_close,
                    post_event_return_pct, directional_hit, re_screen_exploration_id
                )
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (company_id, event_type, event_date) DO NOTHING
                """,
                (
                    cid,
                    tkr,
                    ev["event_id"],
                    ev["event_type"],
                    ev["title"] or "",
                    ev_date,
                    n_exp,
                    pre_score,
                    pre_px,
                    post_px,
                    drift_pct,
                    dir_hit,
                    exp_id,
                ),
            )
            records.append(
                {
                    "ticker": tkr,
                    "event_type": ev["event_type"],
                    "event_date": str(ev_date),
                    "verdicts_expired": n_exp,
                    "pre_event_consensus": pre_score,
                    "post_event_return_pct": drift_pct,
                    "directional_hit": dir_hit,
                    "re_screen_exploration_id": exp_id,
                }
            )
        conn.commit()

    return {
        "events_processed": events_processed,
        "verdicts_expired": expired_total,
        "rescreens_spawned": rescreens_spawned,
        "records": records,
    }


def fetch_catalyst_invalidations(db: Database, *, limit: int = 40) -> dict[str, Any]:
    """Returns recent post-catalyst invalidation & earnings/FDA drift tracking history."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT id, ticker, event_type, event_title, event_date, verdicts_expired,
                   pre_event_consensus::float8 AS pre_event_consensus,
                   pre_event_close::float8 AS pre_event_close,
                   post_event_close::float8 AS post_event_close,
                   post_event_return_pct::float8 AS post_event_return_pct,
                   directional_hit, re_screen_exploration_id, created_at
            FROM catalyst_invalidations
            ORDER BY event_date DESC, id DESC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
    items = [dict(r) for r in rows]
    scored = [i for i in items if i["directional_hit"] is not None]
    hits = sum(1 for i in scored if i["directional_hit"])
    return {
        "total_invalidations": len(items),
        "total_verdicts_expired": sum(int(i["verdicts_expired"] or 0) for i in items),
        "post_catalyst_hit_rate_pct": round(100.0 * hits / len(scored), 1) if scored else None,
        "scored_events": len(scored),
        "items": items,
    }
