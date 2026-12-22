"""Portfolio Risk, Exposure, Beta, Correlation Guardrails & Forward Catalyst Radar ($0 LLM).

Provides:
  1. Pure analytics for Gross/Long/Short/Net exposure, sector concentration, 60D beta vs SPY,
     and high-correlation cluster detection across open model portfolio positions.
  2. Live rebalancing guardrails enforced inside `rebalance_all_model_portfolios`:
     - Max 35% single-sector gross cap (skipped for dedicated single-sector mandates like Biotech/Crypto).
     - Max 2 same-direction positions from any high-correlation cluster (corr >= 0.78).
  3. Forward Catalyst Calendar (`list_upcoming_catalysts`) joining `corporate_events`
     (Earnings, ClinicalTrials Phase 2/3 readouts, S-3 shelves) with live consensus scores
     and open Model Portfolio holdings.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Mapping, Sequence

from bfc.db import Database


def compute_exposure_metrics(
    positions: Sequence[Mapping[str, Any]],
    nav_usd: float,
    *,
    sector_cap_pct: float = 35.0,
) -> dict[str, Any]:
    """Computes gross/long/short/net exposure, cash %, HHI concentration, and sector breakdown."""
    nav = max(1.0, float(nav_usd or 1.0))
    long_usd = 0.0
    short_usd = 0.0
    sector_map: dict[str, dict[str, float]] = {}

    for p in positions:
        alloc = float(p.get("allocated_usd") or 0.0)
        if alloc <= 0:
            continue
        direction = str(p.get("direction") or "bullish").lower()
        sector = str(p.get("sector") or "Unknown")
        sec = sector_map.setdefault(sector, {"long_usd": 0.0, "short_usd": 0.0, "count": 0.0})
        sec["count"] += 1.0
        if direction == "bullish":
            long_usd += alloc
            sec["long_usd"] += alloc
        else:
            short_usd += alloc
            sec["short_usd"] += alloc

    gross_usd = long_usd + short_usd
    net_usd = long_usd - short_usd
    cash_usd = max(0.0, nav - gross_usd)

    sectors: list[dict[str, Any]] = []
    hhi = 0.0
    for sec_name, vals in sector_map.items():
        g = vals["long_usd"] + vals["short_usd"]
        n = vals["long_usd"] - vals["short_usd"]
        g_pct = round(100.0 * g / nav, 1)
        if gross_usd > 0:
            w = g / gross_usd
            hhi += w * w
        sectors.append(
            {
                "sector": sec_name,
                "positions": int(vals["count"]),
                "long_usd": round(vals["long_usd"], 2),
                "short_usd": round(vals["short_usd"], 2),
                "gross_usd": round(g, 2),
                "net_usd": round(n, 2),
                "gross_pct": g_pct,
                "net_pct": round(100.0 * n / nav, 1),
                "breach_cap": g_pct > sector_cap_pct,
            }
        )
    sectors.sort(key=lambda x: x["gross_usd"], reverse=True)
    max_sector = sectors[0]["sector"] if sectors else None
    max_sector_pct = sectors[0]["gross_pct"] if sectors else 0.0

    return {
        "nav_usd": round(nav, 2),
        "long_usd": round(long_usd, 2),
        "short_usd": round(short_usd, 2),
        "gross_usd": round(gross_usd, 2),
        "net_usd": round(net_usd, 2),
        "cash_usd": round(cash_usd, 2),
        "long_pct": round(100.0 * long_usd / nav, 1),
        "short_pct": round(100.0 * short_usd / nav, 1),
        "gross_pct": round(100.0 * gross_usd / nav, 1),
        "net_pct": round(100.0 * net_usd / nav, 1),
        "cash_pct": round(100.0 * cash_usd / nav, 1),
        "hhi_concentration": round(hhi, 3),
        "max_sector": max_sector,
        "max_sector_pct": max_sector_pct,
        "sector_cap_pct": sector_cap_pct,
        "sectors": sectors,
    }


def compute_ols_beta(asset_returns: Sequence[float], bench_returns: Sequence[float]) -> float | None:
    """Computes OLS beta = Cov(r_i, r_m) / Var(r_m) over aligned return series."""
    n = min(len(asset_returns), len(bench_returns))
    if n < 15:
        return None
    ax = asset_returns[-n:]
    bx = bench_returns[-n:]
    mean_a = sum(ax) / n
    mean_b = sum(bx) / n
    cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(ax, bx))
    var_b = sum((b - mean_b) ** 2 for b in bx)
    if var_b <= 1e-12:
        return None
    beta = cov / var_b
    if not math.isfinite(beta):
        return None
    return round(max(-5.0, min(5.0, beta)), 2)


def compute_portfolio_beta(
    positions: Sequence[Mapping[str, Any]],
    nav_usd: float,
    dated_returns_by_cid: Mapping[int, Mapping[str, float]],
    spy_dated_returns: Mapping[str, float],
) -> tuple[float | None, dict[int, float]]:
    """Computes signed NAV-weighted portfolio beta to SPY and per-position 60D betas."""
    nav = max(1.0, float(nav_usd or 1.0))
    per_cid_beta: dict[int, float] = {}
    weighted_beta = 0.0
    covered_weight = 0.0

    for p in positions:
        cid = int(p.get("company_id") or 0)
        alloc = float(p.get("allocated_usd") or 0.0)
        if cid <= 0 or alloc <= 0:
            continue
        asset_map = dated_returns_by_cid.get(cid)
        if not asset_map:
            continue
        common_dates = sorted(set(asset_map.keys()) & set(spy_dated_returns.keys()))
        if len(common_dates) < 15:
            continue
        a_rets = [asset_map[d] for d in common_dates]
        b_rets = [spy_dated_returns[d] for d in common_dates]
        beta = compute_ols_beta(a_rets, b_rets)
        if beta is None:
            continue
        per_cid_beta[cid] = beta
        sign = 1.0 if str(p.get("direction") or "bullish").lower() == "bullish" else -1.0
        w = alloc / nav
        weighted_beta += sign * w * beta
        covered_weight += w

    if covered_weight <= 0:
        return None, per_cid_beta
    return round(weighted_beta, 2), per_cid_beta


def detect_correlation_clusters(
    positions: Sequence[Mapping[str, Any]],
    pair_corrs: Mapping[tuple[int, int], float],
    *,
    threshold: float = 0.65,
) -> list[dict[str, Any]]:
    """Detects high-correlation pairs among currently open positions."""
    pos_list = list(positions)
    alerts: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for i in range(len(pos_list)):
        for j in range(i + 1, len(pos_list)):
            a, b = pos_list[i], pos_list[j]
            cid_a = int(a.get("company_id") or 0)
            cid_b = int(b.get("company_id") or 0)
            if cid_a <= 0 or cid_b <= 0 or cid_a == cid_b:
                continue
            key = (min(cid_a, cid_b), max(cid_a, cid_b))
            if key in seen:
                continue
            corr = pair_corrs.get(key)
            if corr is None or corr < threshold:
                continue
            seen.add(key)
            dir_a = str(a.get("direction") or "bullish").lower()
            dir_b = str(b.get("direction") or "bullish").lower()
            same_dir = dir_a == dir_b
            alerts.append(
                {
                    "ticker_a": a.get("ticker"),
                    "ticker_b": b.get("ticker"),
                    "direction_a": dir_a,
                    "direction_b": dir_b,
                    "same_direction": same_dir,
                    "correlation": round(float(corr), 3),
                    "combined_usd": round(float(a.get("allocated_usd") or 0.0) + float(b.get("allocated_usd") or 0.0), 2),
                    "risk_note": "Amplifies factor exposure (same side)" if same_dir else "Natural pair hedge (opposite sides)",
                }
            )
    alerts.sort(key=lambda x: (not x["same_direction"], -x["correlation"]))
    return alerts


def check_entry_guardrails(
    open_positions: Sequence[Mapping[str, Any]],
    *,
    candidate_cid: int,
    candidate_sector: str,
    candidate_direction: str,
    candidate_alloc_usd: float,
    nav_usd: float,
    pair_corrs: Mapping[tuple[int, int], float],
    single_sector_mandate: bool = False,
    max_sector_pct: float = 35.0,
    max_corr_peers: int = 2,
    corr_threshold: float = 0.78,
) -> tuple[bool, str | None]:
    """Enforces sector concentration & correlation-cluster guardrails before opening a new trade."""
    nav = max(1.0, float(nav_usd or 1.0))

    # 1. Single-sector gross concentration cap (bypassed for dedicated Biotech / Crypto mandates)
    if not single_sector_mandate:
        sec_usd = sum(
            float(p.get("allocated_usd") or 0.0)
            for p in open_positions
            if str(p.get("sector") or "") == candidate_sector
        )
        projected_pct = 100.0 * (sec_usd + candidate_alloc_usd) / nav
        if projected_pct > max_sector_pct:
            return (
                False,
                f"Sector cap guard: {candidate_sector} would reach {projected_pct:.1f}% > {max_sector_pct:.0f}% cap",
            )

    # 2. Same-direction high-correlation cluster cap
    corr_peers: list[str] = []
    for p in open_positions:
        if str(p.get("direction") or "").lower() != candidate_direction.lower():
            continue
        other_cid = int(p.get("company_id") or 0)
        if other_cid <= 0 or other_cid == candidate_cid:
            continue
        key = (min(candidate_cid, other_cid), max(candidate_cid, other_cid))
        corr = pair_corrs.get(key)
        if corr is not None and corr >= corr_threshold:
            corr_peers.append(str(p.get("ticker") or other_cid))
    if len(corr_peers) >= max_corr_peers:
        return (
            False,
            f"Correlation cluster guard: already holding {len(corr_peers)} same-side peers >= {corr_threshold:.2f} ({', '.join(corr_peers[:3])})",
        )

    return True, None


def _load_pair_correlations(conn, cids: Sequence[int]) -> dict[tuple[int, int], float]:
    """Loads pairwise 5Y statistical correlations from `company_relations`."""
    uniq = sorted({int(c) for c in cids if c})
    if len(uniq) < 2:
        return {}
    rows = conn.execute(
        """
        SELECT LEAST(src_company_id, dst_company_id) AS a,
               GREATEST(src_company_id, dst_company_id) AS b,
               MAX(confidence)::float8 AS corr
        FROM company_relations
        WHERE rel = 'correlated_peer'
          AND src_company_id = ANY(%s)
          AND dst_company_id = ANY(%s)
        GROUP BY 1, 2
        """,
        (uniq, uniq),
    ).fetchall()
    return {(int(r["a"]), int(r["b"])): float(r["corr"]) for r in rows}


def _load_daily_returns(conn, cids: Sequence[int], *, days: int = 95) -> dict[int, dict[str, float]]:
    """Loads daily simple returns over the last `days` calendar days for `cids`."""
    uniq = sorted({int(c) for c in cids if c})
    if not uniq:
        return {}
    rows = conn.execute(
        """
        SELECT company_id, ts::date AS d, close::float8 AS close
        FROM market_bars_1m
        WHERE company_id = ANY(%s)
          AND ts >= now() - make_interval(days => %s)
          AND close > 0
        ORDER BY company_id ASC, ts ASC
        """,
        (uniq, days),
    ).fetchall()
    by_cid: dict[int, list[tuple[str, float]]] = {}
    for r in rows:
        by_cid.setdefault(int(r["company_id"]), []).append((str(r["d"]), float(r["close"])))

    out: dict[int, dict[str, float]] = {}
    for cid, pts in by_cid.items():
        rmap: dict[str, float] = {}
        for i in range(1, len(pts)):
            prev_c = pts[i - 1][1]
            cur_d, cur_c = pts[i]
            if prev_c > 0:
                rmap[cur_d] = (cur_c / prev_c) - 1.0
        if rmap:
            out[cid] = rmap
    return out


def compute_model_portfolio_risk(db: Database, portfolio_code: str) -> dict[str, Any] | None:
    """Computes full exposure, sector concentration, beta-to-SPY, correlation & catalyst risk report."""
    with db.connection() as conn:
        pf = conn.execute(
            "SELECT * FROM model_portfolios WHERE code = %s",
            (portfolio_code,),
        ).fetchone()
        if not pf:
            return None

        positions = conn.execute(
            """
            SELECT id, company_id, ticker, sector, direction, structure_kind,
                   allocated_usd::float8 AS allocated_usd,
                   entry_px::float8 AS entry_px,
                   mark_px::float8 AS mark_px,
                   unrealized_usd::float8 AS unrealized_usd,
                   unrealized_pct::float8 AS unrealized_pct
            FROM model_portfolio_positions
            WHERE portfolio_id = %s AND status = 'open'
            ORDER BY allocated_usd DESC
            """,
            (pf["id"],),
        ).fetchall()

        nav_row = conn.execute(
            """
            SELECT nav_usd::float8 AS nav_usd
            FROM model_portfolio_nav_history
            WHERE portfolio_id = %s
            ORDER BY snap_date DESC LIMIT 1
            """,
            (pf["id"],),
        ).fetchone()
        nav_usd = float(nav_row["nav_usd"]) if nav_row else float(pf["starting_capital_usd"])

        pos_dicts = [dict(p) for p in positions]
        cids = [int(p["company_id"]) for p in pos_dicts]

        single_sector_mandate = len(pf["sector_filter"] or []) == 1
        exposure = compute_exposure_metrics(pos_dicts, nav_usd, sector_cap_pct=100.0 if single_sector_mandate else 35.0)
        pair_corrs = _load_pair_correlations(conn, cids)
        clusters = detect_correlation_clusters(pos_dicts, pair_corrs, threshold=0.65)

        # 60D Beta vs SPY
        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        spy_cid = int(spy_row["id"]) if spy_row else None
        port_beta: float | None = None
        per_pos_beta: dict[int, float] = {}
        if spy_cid and cids:
            rets = _load_daily_returns(conn, [*cids, spy_cid], days=95)
            spy_rets = rets.get(spy_cid, {})
            if spy_rets:
                port_beta, per_pos_beta = compute_portfolio_beta(pos_dicts, nav_usd, rets, spy_rets)

        # Upcoming 14D Catalysts on open positions
        catalysts_14d: list[dict[str, Any]] = []
        if cids:
            ev_rows = conn.execute(
                """
                SELECT c.ticker, ce.event_type, ce.title, ce.event_date, ce.is_binary,
                       (ce.event_date - CURRENT_DATE) AS days_until
                FROM corporate_events ce
                JOIN companies c ON c.id = ce.company_id
                WHERE ce.company_id = ANY(%s)
                  AND ce.event_date >= CURRENT_DATE
                  AND ce.event_date <= CURRENT_DATE + 14
                ORDER BY ce.event_date ASC, c.ticker ASC
                """,
                (cids,),
            ).fetchall()
            pos_by_tkr = {p["ticker"]: p for p in pos_dicts}
            for ev in ev_rows:
                p_info = pos_by_tkr.get(ev["ticker"], {})
                catalysts_14d.append(
                    {
                        "ticker": ev["ticker"],
                        "event_type": ev["event_type"],
                        "title": ev["title"],
                        "event_date": str(ev["event_date"]),
                        "days_until": int(ev["days_until"] or 0),
                        "is_binary": bool(ev["is_binary"]),
                        "direction": p_info.get("direction"),
                        "allocated_usd": p_info.get("allocated_usd"),
                    }
                )

    same_dir_clusters = [c for c in clusters if c["same_direction"]]
    sector_breaches = [s for s in exposure["sectors"] if s["breach_cap"]]
    warnings: list[str] = []
    if sector_breaches and not single_sector_mandate:
        top = sector_breaches[0]
        warnings.append(f"{top['sector']} is {top['gross_pct']}% of NAV (above 35% cap — new entries blocked)")
    if same_dir_clusters:
        warnings.append(f"{len(same_dir_clusters)} same-side correlated pair(s) >= 0.65 (factor clustering)")
    if catalysts_14d:
        warnings.append(f"{len(catalysts_14d)} open position(s) face an Earnings/FDA catalyst within 14 days")
    if port_beta is not None and abs(port_beta) >= 1.1:
        warnings.append(f"Directional market beta is elevated ({port_beta:+.2f} vs SPY)")

    if len(warnings) >= 2 or (sector_breaches and not single_sector_mandate):
        risk_grade = "CONCENTRATED"
    elif warnings:
        risk_grade = "ELEVATED"
    else:
        risk_grade = "HEALTHY"

    return {
        "code": pf["code"],
        "name": pf["name"],
        "risk_grade": risk_grade,
        "single_sector_mandate": single_sector_mandate,
        "guardrails": {
            "max_sector_pct": 100.0 if single_sector_mandate else 35.0,
            "max_same_side_corr_peers": 2,
            "corr_block_threshold": 0.78,
        },
        "warnings": warnings,
        "exposure": exposure,
        "portfolio_beta_spy": port_beta,
        "position_betas": {p["ticker"]: per_pos_beta.get(int(p["company_id"])) for p in pos_dicts},
        "correlation_clusters": clusters[:15],
        "upcoming_catalysts_14d": catalysts_14d,
    }


def list_upcoming_catalysts(
    db: Database,
    *,
    user_handle: str = "bud",
    days: int = 30,
    event_type: str | None = None,
    sector: str | None = None,
    only_held: bool = False,
    limit: int = 250,
) -> dict[str, Any]:
    """Returns upcoming corporate/clinical catalysts cross-linked to live consensus & model holdings."""
    days_clamped = max(1, min(365, int(days)))
    today = date.today()
    cutoff = today + timedelta(days=days_clamped)

    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        uid = u["id"] if u else None

        # Open positions across all active model portfolios
        held_rows = conn.execute(
            """
            SELECT p.company_id, mp.code AS model_code, mp.name AS model_name,
                   p.direction, p.structure_kind, p.allocated_usd::float8 AS allocated_usd
            FROM model_portfolio_positions p
            JOIN model_portfolios mp ON mp.id = p.portfolio_id
            WHERE p.status = 'open' AND mp.is_active = true
            """
        ).fetchall()
        held_by_cid: dict[int, list[dict[str, Any]]] = {}
        for h in held_rows:
            held_by_cid.setdefault(int(h["company_id"]), []).append(
                {
                    "model_code": h["model_code"],
                    "model_name": h["model_name"],
                    "direction": h["direction"],
                    "structure_kind": h["structure_kind"],
                    "allocated_usd": round(float(h["allocated_usd"] or 0.0), 0),
                }
            )

        # Summary KPIs across the full 90D window (independent of active filter)
        kpi_row = conn.execute(
            """
            SELECT
                COUNT(*) FILTER (WHERE event_date <= CURRENT_DATE + 7) AS next_7d,
                COUNT(*) FILTER (WHERE event_date <= CURRENT_DATE + 14) AS next_14d,
                COUNT(*) FILTER (WHERE event_date <= CURRENT_DATE + 30) AS next_30d,
                COUNT(*) FILTER (WHERE event_type = 'clinical_readout' AND event_date <= CURRENT_DATE + 90) AS clinical_90d,
                COUNT(*) FILTER (WHERE event_type = 'earnings' AND event_date <= CURRENT_DATE + 30) AS earnings_30d,
                COUNT(*) FILTER (WHERE event_type = 'macro' AND event_date <= CURRENT_DATE + 30) AS macro_30d
            FROM corporate_events
            WHERE event_date >= CURRENT_DATE AND event_date <= CURRENT_DATE + 90
            """
        ).fetchone()

        held_cids = list(held_by_cid.keys())
        held_risk_14d = 0
        if held_cids:
            hr = conn.execute(
                """
                SELECT COUNT(DISTINCT company_id) AS cnt
                FROM corporate_events
                WHERE company_id = ANY(%s)
                  AND event_date >= CURRENT_DATE
                  AND event_date <= CURRENT_DATE + 14
                """,
                (held_cids,),
            ).fetchone()
            held_risk_14d = int(hr["cnt"] or 0) if hr else 0

        # Query filtered upcoming catalyst list
        where = ["ce.event_date >= %s", "ce.event_date <= %s", "c.is_active = true"]
        params: list[Any] = [today, cutoff]
        if event_type and event_type != "all":
            where.append("ce.event_type = %s")
            params.append(event_type)
        if sector and sector != "all":
            where.append("c.sector = %s")
            params.append(sector)
        if only_held:
            if not held_cids:
                return {
                    "days": days_clamped,
                    "kpis": {
                        "next_7d": int(kpi_row["next_7d"] or 0) if kpi_row else 0,
                        "next_14d": int(kpi_row["next_14d"] or 0) if kpi_row else 0,
                        "next_30d": int(kpi_row["next_30d"] or 0) if kpi_row else 0,
                        "earnings_30d": int(kpi_row["earnings_30d"] or 0) if kpi_row else 0,
                        "macro_30d": int(kpi_row["macro_30d"] or 0) if kpi_row else 0,
                        "clinical_90d": int(kpi_row["clinical_90d"] or 0) if kpi_row else 0,
                        "held_positions_at_risk_14d": held_risk_14d,
                    },
                    "events": [],
                }
            where.append("ce.company_id = ANY(%s)")
            params.append(held_cids)

        sql = f"""
            WITH dedup AS (
                SELECT DISTINCT ON (ce.company_id, ce.event_type, CASE WHEN ce.event_type = 'earnings' THEN 'next' ELSE ce.external_id END)
                       ce.id, ce.company_id, ce.event_type, ce.title, ce.event_date, ce.is_binary, ce.external_id
                FROM corporate_events ce
                JOIN companies c ON c.id = ce.company_id
                WHERE {' AND '.join(where)}
                ORDER BY ce.company_id, ce.event_type,
                         CASE WHEN ce.event_type = 'earnings' THEN 'next' ELSE ce.external_id END,
                         (ce.external_id LIKE 'fmp_earn_%%') DESC,
                         ce.event_date ASC
            )
            SELECT ce.id, ce.company_id, c.ticker, c.name, c.sector, c.industry,
                   ce.event_type, ce.title, ce.event_date, ce.is_binary, ce.external_id,
                   (ce.event_date - CURRENT_DATE) AS days_until,
                   b.close::float8 AS latest_close,
                   sig.consensus_score::float8 AS consensus_score,
                   sig.bullish_desks, sig.bearish_desks, sig.desks_reporting
            FROM dedup ce
            JOIN companies c ON c.id = ce.company_id
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
            ) b ON true
            LEFT JOIN v_user_consensus_signals sig
              ON sig.company_id = c.id AND sig.user_id = %s
            ORDER BY ce.event_date ASC, (ce.event_type = 'macro') DESC, (sig.consensus_score IS NOT NULL) DESC, ABS(COALESCE(sig.consensus_score, 0)) DESC, c.ticker ASC
            LIMIT %s
        """
        rows = conn.execute(sql, [*params, uid, limit]).fetchall()

    events: list[dict[str, Any]] = []
    for r in rows:
        cid = int(r["company_id"])
        held_models = held_by_cid.get(cid, [])
        events.append(
            {
                "id": int(r["id"]),
                "ticker": r["ticker"],
                "name": r["name"],
                "sector": r["sector"],
                "industry": r["industry"],
                "event_type": r["event_type"],
                "title": r["title"],
                "event_date": str(r["event_date"]),
                "days_until": int(r["days_until"] or 0),
                "is_binary": bool(r["is_binary"]),
                "external_id": r["external_id"],
                "latest_close": round(float(r["latest_close"]), 2) if r["latest_close"] is not None else None,
                "consensus_score": round(float(r["consensus_score"]), 3) if r["consensus_score"] is not None else None,
                "bullish_desks": int(r["bullish_desks"] or 0) if r["desks_reporting"] else 0,
                "bearish_desks": int(r["bearish_desks"] or 0) if r["desks_reporting"] else 0,
                "desks_reporting": int(r["desks_reporting"] or 0),
                "held_in_models": held_models,
                "held_count": len(held_models),
            }
        )

    return {
        "days": days_clamped,
        "kpis": {
            "next_7d": int(kpi_row["next_7d"] or 0) if kpi_row else 0,
            "next_14d": int(kpi_row["next_14d"] or 0) if kpi_row else 0,
            "next_30d": int(kpi_row["next_30d"] or 0) if kpi_row else 0,
            "earnings_30d": int(kpi_row["earnings_30d"] or 0) if kpi_row else 0,
            "clinical_90d": int(kpi_row["clinical_90d"] or 0) if kpi_row else 0,
            "held_positions_at_risk_14d": held_risk_14d,
        },
        "events": events,
    }
