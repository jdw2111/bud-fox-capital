"""FMP Stable Street Intelligence Ingestor (Forward Estimates, Revisions, Grades, News & Earnings Calendar).

Writes directly into existing `evidence_snapshots` (`snapshot_kind='fmp_street_intel'`)
and `corporate_events` (`event_type='earnings'`) — zero new schema bloat.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import date, timedelta
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ingest.fmp_intel")

FMP_STABLE = "https://financialmodelingprep.com/stable"


# ---------------------------------------------------------------------------
# Pure Deterministic Street-Intelligence Summarizer (100% Unit-Testable)
# ---------------------------------------------------------------------------


def summarize_fmp_street_intel(
    *,
    ticker: str,
    spot_px: float | None,
    estimates: list[dict[str, Any]] | None,
    grades: list[dict[str, Any]] | None,
    grades_consensus: dict[str, Any] | None,
    pt_consensus: dict[str, Any] | None,
    pt_summary: dict[str, Any] | None,
    news: list[dict[str, Any]] | None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Compresses raw FMP /stable payloads into a compact, provenance-ready JSON intelligence packet."""
    today = as_of or date.today()
    cutoff_90d = today - timedelta(days=90)

    # 1. Forward Annual Estimates (sorted ascending by fiscal date, keep future / latest 3)
    fwd_est: list[dict[str, Any]] = []
    for e in sorted(estimates or [], key=lambda x: str(x.get("date") or "")):
        dt_s = str(e.get("date") or "")[:10]
        if not dt_s:
            continue
        fwd_est.append(
            {
                "fiscal_end": dt_s,
                "rev_avg": e.get("revenueAvg"),
                "eps_avg": e.get("epsAvg"),
                "ebitda_avg": e.get("ebitdaAvg"),
                "num_analysts_eps": e.get("numAnalystsEps"),
            }
        )
    # Keep closest 2 forward years + prior anchor if available
    future_est = [x for x in fwd_est if x["fiscal_end"] >= str(today - timedelta(days=90))][:3]
    if not future_est:
        future_est = fwd_est[-2:]

    fwd_rev_growth_pct = None
    fwd_eps_growth_pct = None
    if len(future_est) >= 2:
        r0, r1 = future_est[0].get("rev_avg"), future_est[1].get("rev_avg")
        if r0 and r1 and float(r0) > 0:
            fwd_rev_growth_pct = round(((float(r1) / float(r0)) - 1.0) * 100.0, 2)
        e0, e1 = future_est[0].get("eps_avg"), future_est[1].get("eps_avg")
        if e0 and e1 and abs(float(e0)) > 0.05 and float(e0) > 0:
            fwd_eps_growth_pct = round(((float(e1) / float(e0)) - 1.0) * 100.0, 2)

    # 2. Price Target Consensus & Revision Velocity (1M vs 3M vs 1Y)
    pt_c = pt_consensus or {}
    pt_s = pt_summary or {}
    pt_med = float(pt_c["targetMedian"]) if pt_c.get("targetMedian") else None
    pt_avg = float(pt_c["targetConsensus"]) if pt_c.get("targetConsensus") else None
    pt_ref = pt_med or pt_avg
    pt_upside_pct = (
        round(((pt_ref / float(spot_px)) - 1.0) * 100.0, 2)
        if (pt_ref and spot_px and float(spot_px) > 0)
        else None
    )
    pt_1m = float(pt_s["lastMonthAvgPriceTarget"]) if pt_s.get("lastMonthAvgPriceTarget") else None
    pt_3m = float(pt_s["lastQuarterAvgPriceTarget"]) if pt_s.get("lastQuarterAvgPriceTarget") else None
    pt_1y = float(pt_s["lastYearAvgPriceTarget"]) if pt_s.get("lastYearAvgPriceTarget") else None
    pt_rev_1m_vs_3m_pct = round(((pt_1m / pt_3m) - 1.0) * 100.0, 2) if (pt_1m and pt_3m and pt_3m > 0) else None
    pt_rev_1m_vs_1y_pct = round(((pt_1m / pt_1y) - 1.0) * 100.0, 2) if (pt_1m and pt_1y and pt_1y > 0) else None

    # 3. 90-Day Analyst Upgrade/Downgrade Momentum
    upgrades_90d = 0
    downgrades_90d = 0
    recent_actions: list[dict[str, str]] = []
    for g in (grades or [])[:40]:
        gd_s = str(g.get("date") or "")[:10]
        try:
            gd = date.fromisoformat(gd_s)
        except Exception:  # noqa: BLE001
            continue
        if gd < cutoff_90d:
            continue
        act = str(g.get("action") or "").lower()
        if "up" in act:
            upgrades_90d += 1
        elif "down" in act:
            downgrades_90d += 1
        if len(recent_actions) < 5:
            recent_actions.append(
                {
                    "date": gd_s,
                    "firm": str(g.get("gradingCompany") or "")[:40],
                    "action": act or "maintain",
                    "from": str(g.get("previousGrade") or ""),
                    "to": str(g.get("newGrade") or ""),
                }
            )

    gc = grades_consensus or {}
    consensus_counts = {
        "strong_buy": gc.get("strongBuy"),
        "buy": gc.get("buy"),
        "hold": gc.get("hold"),
        "sell": gc.get("sell"),
        "strong_sell": gc.get("strongSell"),
        "rating": gc.get("consensus"),
    }

    # 4. Clean Institutional News (top 5 headlines + concise snippets)
    clean_news: list[dict[str, str]] = []
    for n in (news or [])[:5]:
        title = str(n.get("title") or "").strip()
        if not title:
            continue
        clean_news.append(
            {
                "date": str(n.get("publishedDate") or "")[:16],
                "publisher": str(n.get("publisher") or n.get("site") or "")[:36],
                "title": title[:180],
                "snippet": str(n.get("text") or "").strip()[:220],
            }
        )

    return {
        "ticker": ticker.upper(),
        "as_of_date": str(today),
        "forward_estimates": future_est,
        "fwd_rev_growth_pct": fwd_rev_growth_pct,
        "fwd_eps_growth_pct": fwd_eps_growth_pct,
        "price_target": {
            "consensus": pt_avg,
            "median": pt_med,
            "high": pt_c.get("targetHigh"),
            "low": pt_c.get("targetLow"),
            "upside_pct": pt_upside_pct,
            "last_1m_avg": pt_1m,
            "last_1m_count": pt_s.get("lastMonthCount"),
            "last_3m_avg": pt_3m,
            "rev_1m_vs_3m_pct": pt_rev_1m_vs_3m_pct,
            "rev_1m_vs_1y_pct": pt_rev_1m_vs_1y_pct,
        },
        "analyst_grades": {
            "upgrades_90d": upgrades_90d,
            "downgrades_90d": downgrades_90d,
            "net_upgrades_90d": upgrades_90d - downgrades_90d,
            "consensus": consensus_counts,
            "recent_actions": recent_actions,
        },
        "news": clean_news,
    }


# ---------------------------------------------------------------------------
# Live FMP /stable Ingestors
# ---------------------------------------------------------------------------


def _fmp_get(client: httpx.Client, path: str, params: dict[str, Any]) -> Any:
    try:
        r = client.get(f"{FMP_STABLE}/{path.lstrip('/')}", params=params)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:  # noqa: BLE001
        return None


def sync_fmp_earnings_calendar(
    settings: Settings,
    db: Database,
    *,
    days_ahead: int = 45,
) -> dict[str, int]:
    """Single-call FMP earnings calendar sync into `corporate_events` for all active equities."""
    key = (settings.fmp_api_key or "").strip()
    if not key:
        return {"skipped_no_fmp_key": 1, "events_upserted": 0}

    today = date.today()
    end_d = today + timedelta(days=int(days_ahead))
    with httpx.Client(timeout=25.0, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        rows = _fmp_get(
            client,
            "earnings-calendar",
            {"from": str(today), "to": str(end_d), "apikey": key},
        )
    if not isinstance(rows, list):
        return {"events_upserted": 0, "calendar_rows_fetched": 0}

    with db.connection() as conn:
        tkr_map = {
            str(r["ticker"]).upper(): int(r["id"])
            for r in conn.execute("SELECT id, ticker FROM companies WHERE is_active AND NOT is_etf").fetchall()
        }
        upserted = 0
        for ev in rows:
            sym = str(ev.get("symbol") or "").upper().strip()
            cid = tkr_map.get(sym)
            if not cid:
                continue
            dt_s = str(ev.get("date") or "")[:10]
            if not dt_s:
                continue
            eps_est = ev.get("epsEstimated")
            rev_est = ev.get("revenueEstimated")
            title_parts = [f"{sym} Earnings Release ({dt_s})"]
            if eps_est is not None:
                title_parts.append(f"EPS Est ${float(eps_est):.2f}")
            if rev_est is not None and float(rev_est) > 0:
                title_parts.append(f"Rev Est ${float(rev_est)/1e9:.2f}B" if float(rev_est) >= 1e9 else f"Rev Est ${float(rev_est)/1e6:.0f}M")
            conn.execute(
                """
                INSERT INTO corporate_events (
                    company_id, event_type, title, event_date, is_binary, external_id, payload
                ) VALUES (%s, 'earnings', %s, %s::date, TRUE, %s, %s::jsonb)
                ON CONFLICT (company_id, event_type, external_id) DO UPDATE
                SET title = EXCLUDED.title,
                    event_date = EXCLUDED.event_date,
                    payload = EXCLUDED.payload
                """,
                (
                    cid,
                    " · ".join(title_parts),
                    dt_s,
                    f"fmp_earn_{dt_s}",
                    json.dumps(
                        {
                            "source": "fmp_stable",
                            "eps_estimated": eps_est,
                            "revenue_estimated": rev_est,
                            "last_updated": ev.get("lastUpdated"),
                        }
                    ),
                ),
            )
            upserted += 1
        conn.commit()
    return {"calendar_rows_fetched": len(rows), "events_upserted": upserted}


def sync_fmp_street_intel(
    settings: Settings,
    db: Database,
    *,
    limit: int = 120,
    stale_hours: int = 20,
) -> dict[str, int]:
    """Fetches forward estimates, analyst revisions, price targets & news into `evidence_snapshots`."""
    key = (settings.fmp_api_key or "").strip()
    if not key:
        return {"skipped_no_fmp_key": 1, "snapshots_saved": 0}

    with db.connection() as conn:
        targets = conn.execute(
            """
            WITH latest_fmp AS (
                SELECT company_id, MAX(as_of_ts) AS last_ts
                FROM evidence_snapshots
                WHERE snapshot_kind = 'fmp_street_intel'
                GROUP BY company_id
            ),
            latest_px AS (
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS close
                FROM market_bars_1m
                ORDER BY company_id, ts DESC
            )
            SELECT c.id, c.ticker, px.close AS spot_px
            FROM companies c
            LEFT JOIN latest_fmp f ON f.company_id = c.id
            LEFT JOIN latest_px px ON px.company_id = c.id
            WHERE c.is_active AND NOT c.is_etf
              AND COALESCE(c.sector, '') <> 'Crypto'
              AND (f.last_ts IS NULL OR f.last_ts < now() - (%s || ' hours')::interval)
            ORDER BY (f.last_ts IS NULL) DESC, COALESCE(c.adv_usd_20d, 0) DESC
            LIMIT %s
            """,
            (int(stale_hours), int(limit)),
        ).fetchall()

    saved = 0
    errors = 0
    with httpx.Client(timeout=15.0, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for row in targets:
            cid = int(row["id"])
            sym = str(row["ticker"]).upper()
            spot = float(row["spot_px"]) if row["spot_px"] else None
            try:
                est = _fmp_get(client, "analyst-estimates", {"symbol": sym, "period": "annual", "limit": 4, "apikey": key})
                grd = _fmp_get(client, "grades", {"symbol": sym, "limit": 30, "apikey": key})
                g_con = _fmp_get(client, "grades-consensus", {"symbol": sym, "apikey": key})
                pt_con = _fmp_get(client, "price-target-consensus", {"symbol": sym, "apikey": key})
                pt_sum = _fmp_get(client, "price-target-summary", {"symbol": sym, "apikey": key})
                nws = _fmp_get(client, "news/stock", {"symbols": sym, "limit": 5, "apikey": key})

                packet = summarize_fmp_street_intel(
                    ticker=sym,
                    spot_px=spot,
                    estimates=est if isinstance(est, list) else [],
                    grades=grd if isinstance(grd, list) else [],
                    grades_consensus=g_con[0] if (isinstance(g_con, list) and g_con) else (g_con if isinstance(g_con, dict) else {}),
                    pt_consensus=pt_con[0] if (isinstance(pt_con, list) and pt_con) else (pt_con if isinstance(pt_con, dict) else {}),
                    pt_summary=pt_sum[0] if (isinstance(pt_sum, list) and pt_sum) else (pt_sum if isinstance(pt_sum, dict) else {}),
                    news=nws if isinstance(nws, list) else [],
                )
                payload_txt = json.dumps(packet, sort_keys=True, default=str)
                sha = hashlib.sha256(payload_txt.encode("utf-8")).hexdigest()
                with db.connection() as conn:
                    conn.execute(
                        """
                        INSERT INTO evidence_snapshots (company_id, source_vendor, snapshot_kind, sha256, payload)
                        VALUES (%s, 'fmp_stable', 'fmp_street_intel', %s, %s::jsonb)
                        """,
                        (cid, sha, payload_txt),
                    )
                    conn.commit()
                saved += 1
                time.sleep(0.08)  # polite FMP rate pacing (~12 tickers/sec -> well within Starter/Premium limits)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.debug("FMP street intel failed for %s: %s", sym, exc)

    return {"targets": len(targets), "snapshots_saved": saved, "errors": errors}


def backfill_fmp_historical_warehouse(
    settings: Settings,
    db: Database,
    *,
    limit: int = 750,
    force: bool = False,
) -> dict[str, int]:
    """Permanently banks 10Y Wall Street grades, estimates, valuation ratios & EPS/Rev surprises locally.

    Resumable by default: skips tickers already present in `analyst_estimates_history` unless `force=True`.
    """
    key = (settings.fmp_api_key or "").strip()
    if not key:
        return {"skipped_no_fmp_key": 1}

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
                LEFT JOIN (SELECT DISTINCT company_id FROM analyst_estimates_history) ae ON ae.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
                  AND ae.company_id IS NULL
                ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
                LIMIT %s
                """,
                (int(limit),),
            ).fetchall()

    grades_saved = 0
    estimates_saved = 0
    earnings_saved = 0
    done_syms = 0
    errors = 0

    with httpx.Client(timeout=20.0, headers={"User-Agent": "BudFoxCapital/1.0"}) as client:
        for idx, row in enumerate(targets, 1):
            cid = int(row["id"])
            sym = str(row["ticker"]).upper()
            try:
                grd = _fmp_get(client, "grades", {"symbol": sym, "limit": 250, "apikey": key})
                est = _fmp_get(client, "analyst-estimates", {"symbol": sym, "period": "annual", "limit": 10, "apikey": key})
                rat = _fmp_get(client, "ratios", {"symbol": sym, "period": "annual", "limit": 10, "apikey": key})
                km = _fmp_get(client, "key-metrics", {"symbol": sym, "period": "annual", "limit": 10, "apikey": key})
                earn = _fmp_get(client, "earnings", {"symbol": sym, "limit": 40, "apikey": key})

                # Index ratios & key metrics by fiscal year for compact attachment
                rat_by_yr: dict[str, dict[str, Any]] = {}
                for r_item in (rat if isinstance(rat, list) else []):
                    yr = str(r_item.get("fiscalYear") or str(r_item.get("date") or "")[:4])
                    if yr:
                        rat_by_yr[yr] = {
                            "gross_margin": r_item.get("grossProfitMargin"),
                            "ebit_margin": r_item.get("ebitMargin"),
                            "net_margin": r_item.get("netProfitMargin"),
                            "pe": r_item.get("priceToEarningsRatio"),
                            "ps": r_item.get("priceToSalesRatio"),
                            "pfcf": r_item.get("priceToFreeCashFlowRatio"),
                            "debt_to_equity": r_item.get("debtToEquityRatio"),
                        }
                for km_item in (km if isinstance(km, list) else []):
                    yr = str(km_item.get("fiscalYear") or str(km_item.get("date") or "")[:4])
                    if yr:
                        rat_by_yr.setdefault(yr, {}).update(
                            {
                                "ev_to_ebitda": km_item.get("evToEBITDA"),
                                "roic": km_item.get("returnOnInvestedCapital"),
                                "fcf_yield": km_item.get("freeCashFlowYield"),
                                "market_cap": km_item.get("marketCap"),
                            }
                        )

                grade_tuples = []
                for g in (grd if isinstance(grd, list) else []):
                    gd = str(g.get("date") or "")[:10]
                    firm = str(g.get("gradingCompany") or "").strip()[:80]
                    if not gd or not firm:
                        continue
                    grade_tuples.append(
                        (
                            cid,
                            gd,
                            firm,
                            str(g.get("action") or "")[:30],
                            str(g.get("previousGrade") or "")[:40],
                            str(g.get("newGrade") or "")[:40],
                        )
                    )

                est_tuples = []
                for e in (est if isinstance(est, list) else []):
                    fd = str(e.get("date") or "")[:10]
                    if not fd:
                        continue
                    yr = fd[:4]
                    est_tuples.append(
                        (
                            cid,
                            fd,
                            e.get("revenueLow"),
                            e.get("revenueHigh"),
                            e.get("revenueAvg"),
                            e.get("epsLow"),
                            e.get("epsHigh"),
                            e.get("epsAvg"),
                            e.get("ebitdaAvg"),
                            e.get("numAnalystsEps"),
                            json.dumps(rat_by_yr.get(yr, {})),
                        )
                    )
                # Ensure ratios-only historical years are also stored even if no estimate row exists
                est_dates = {t[1][:4] for t in est_tuples}
                for yr, rdict in rat_by_yr.items():
                    if yr not in est_dates and len(yr) == 4 and yr.isdigit():
                        est_tuples.append((cid, f"{yr}-12-31", None, None, None, None, None, None, None, None, json.dumps(rdict)))

                earn_tuples = []
                for er in (earn if isinstance(earn, list) else []):
                    rd = str(er.get("date") or "")[:10]
                    ea = er.get("epsActual")
                    ee = er.get("epsEstimated")
                    ra = er.get("revenueActual")
                    re_est = er.get("revenueEstimated")
                    if not rd or (ea is None and ra is None):
                        continue
                    eps_surp = round(((float(ea) - float(ee)) / abs(float(ee))) * 100.0, 3) if (ea is not None and ee is not None and abs(float(ee)) > 1e-4) else None
                    rev_surp = round(((float(ra) - float(re_est)) / abs(float(re_est))) * 100.0, 3) if (ra is not None and re_est is not None and abs(float(re_est)) > 1e3) else None
                    if eps_surp is not None:
                        eps_surp = max(-9999.0, min(9999.0, eps_surp))
                    if rev_surp is not None:
                        rev_surp = max(-9999.0, min(9999.0, rev_surp))
                    earn_tuples.append((cid, rd, ea, ee, eps_surp, ra, re_est, rev_surp))

                with db.connection() as conn:
                    with conn.cursor() as cur:
                        if grade_tuples:
                            cur.executemany(
                                """
                                INSERT INTO analyst_grade_history (company_id, grade_date, firm, action, prev_grade, new_grade)
                                VALUES (%s, %s::date, %s, %s, %s, %s)
                                ON CONFLICT (company_id, grade_date, firm, new_grade) DO NOTHING
                                """,
                                grade_tuples,
                            )
                        if est_tuples:
                            cur.executemany(
                                """
                                INSERT INTO analyst_estimates_history (
                                    company_id, fiscal_date, rev_low, rev_high, rev_avg,
                                    eps_low, eps_high, eps_avg, ebitda_avg, num_analysts_eps, ratios_json
                                ) VALUES (%s, %s::date, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                                ON CONFLICT (company_id, fiscal_date) DO UPDATE SET
                                    rev_avg = COALESCE(EXCLUDED.rev_avg, analyst_estimates_history.rev_avg),
                                    eps_avg = COALESCE(EXCLUDED.eps_avg, analyst_estimates_history.eps_avg),
                                    ebitda_avg = COALESCE(EXCLUDED.ebitda_avg, analyst_estimates_history.ebitda_avg),
                                    ratios_json = analyst_estimates_history.ratios_json || EXCLUDED.ratios_json,
                                    updated_at = now()
                                """,
                                est_tuples,
                            )
                        if earn_tuples:
                            cur.executemany(
                                """
                                INSERT INTO earnings_history (
                                    company_id, reported_date, eps_actual, eps_estimate, eps_surprise_pct,
                                    rev_actual_usd, rev_estimate_usd, rev_surprise_pct, source
                                ) VALUES (%s, %s::date, %s, %s, %s, %s, %s, %s, 'fmp_stable')
                                ON CONFLICT (company_id, reported_date) DO UPDATE SET
                                    eps_actual = COALESCE(EXCLUDED.eps_actual, earnings_history.eps_actual),
                                    eps_estimate = COALESCE(EXCLUDED.eps_estimate, earnings_history.eps_estimate),
                                    eps_surprise_pct = COALESCE(EXCLUDED.eps_surprise_pct, earnings_history.eps_surprise_pct),
                                    rev_actual_usd = COALESCE(EXCLUDED.rev_actual_usd, earnings_history.rev_actual_usd),
                                    rev_estimate_usd = COALESCE(EXCLUDED.rev_estimate_usd, earnings_history.rev_estimate_usd),
                                    rev_surprise_pct = COALESCE(EXCLUDED.rev_surprise_pct, earnings_history.rev_surprise_pct),
                                    source = 'fmp_stable',
                                    updated_at = now()
                                """,
                                earn_tuples,
                            )
                    conn.commit()
                grades_saved += len(grade_tuples)
                estimates_saved += len(est_tuples)
                earnings_saved += len(earn_tuples)
                done_syms += 1
                if idx % 25 == 0:
                    log.info(
                        "FMP history backfill progress: %d/%d | grades=%d estimates=%d earnings=%d",
                        idx,
                        len(targets),
                        grades_saved,
                        estimates_saved,
                        earnings_saved,
                    )
                time.sleep(0.10)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                log.debug("FMP history backfill failed for %s: %s", sym, exc)

    return {
        "targets": len(targets),
        "symbols_completed": done_syms,
        "grades_saved": grades_saved,
        "estimates_saved": estimates_saved,
        "earnings_saved": earnings_saved,
        "errors": errors,
    }
