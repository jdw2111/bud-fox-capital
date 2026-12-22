"""10-Year GAAP Financials, Closest-Peer Shadow Bands, Organic vs. M&A Growth,
Forward Consensus Projections, and Historical Trading Multiples ("Rewarded vs. Punished").

All computations run directly on verified TimescaleDB / Postgres tables ($0 LLM):
  - `company_financials` (10Y SEC XBRL 10-K/10-Q/20-F statements + Goodwill & Acquisition cash)
  - `analyst_estimates_history` (Historical + 3Y Forward consensus Rev/EPS/EBITDA + FMP ratios)
  - `earnings_history` (Quarterly EPS & Revenue actual vs. estimate surprises)
  - `market_bars_1m` (15Y price history for fallback period-end valuation multiples)
  - `sec_filings` & `earnings_transcripts` (Verbatim organic growth & M&A contribution receipts)
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ops.financials_analytics")

_MA_ENRICH_COOLDOWN: dict[str, float] = {}
_MA_COOLDOWN_SEC = 21600.0  # 6 hours

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"(])|\n+")
_ORGANIC_MATCH_RE = re.compile(
    r"(?:organic\s+(?:revenue|sales|net\s+sales|top[- ]?line|growth|constant[- ]?currency)"
    r"|acquisitions?\s+(?:contributed|added|accounted\s+for)"
    r"|inorganic\s+(?:growth|revenue|contribution))",
    re.IGNORECASE,
)
_PCT_OR_DOLLAR_RE = re.compile(r"(\d+(?:\.\d+)?\s*%|\$\s*\d+(?:\.\d+)?\s*(?:million|billion|M|B)\b)", re.IGNORECASE)


def _safe_f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _pct(num: float | None, den: float | None, *, lo: float = -200.0, hi: float = 200.0) -> float | None:
    if num is None or den is None or den <= 0:
        return None
    v = (num / den) * 100.0
    if v < lo or v > hi:
        return None
    return round(v, 2)


def _yoy(cur: float | None, prev: float | None, *, lo: float = -95.0, hi: float = 500.0) -> float | None:
    if cur is None or prev is None or prev <= 0:
        return None
    v = ((cur / prev) - 1.0) * 100.0
    if v < lo or v > hi:
        return None
    return round(v, 2)


def _quantile(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def compute_peer_band(values: list[float], *, lo_clip: float = -200.0, hi_clip: float = 400.0) -> dict[str, Any] | None:
    """Computes robust peer shadow range (min, p25, median, p75, max, n) with outlier clipping."""
    clean = sorted(v for v in values if v is not None and lo_clip <= v <= hi_clip)
    if len(clean) < 2:
        return None
    return {
        "min": round(clean[0], 2),
        "p25": round(_quantile(clean, 0.25), 2),
        "median": round(_quantile(clean, 0.50), 2),
        "p75": round(_quantile(clean, 0.75), 2),
        "max": round(clean[-1], 2),
        "n": len(clean),
    }


def classify_organic_ma(
    *,
    acquisitions_cash_usd: float | None,
    goodwill_usd: float | None,
    prev_goodwill_usd: float | None,
    prev_revenue_usd: float | None,
) -> dict[str, Any]:
    """Classifies a fiscal period as ORGANIC, M&A-ASSISTED, HEAVY M&A, or UNKNOWN from XBRL Goodwill & Acq spend."""
    acq_abs = abs(acquisitions_cash_usd) if acquisitions_cash_usd is not None else None
    gw_delta = (
        round(goodwill_usd - prev_goodwill_usd, 2)
        if (goodwill_usd is not None and prev_goodwill_usd is not None)
        else None
    )
    gw_pos = max(0.0, gw_delta) if gw_delta is not None else None

    if prev_revenue_usd is None or prev_revenue_usd <= 0:
        return {
            "tag": "UNKNOWN",
            "acquisitions_cash_usd": round(acq_abs, 2) if acq_abs is not None else None,
            "goodwill_usd": round(goodwill_usd, 2) if goodwill_usd is not None else None,
            "goodwill_delta_usd": gw_delta,
            "ma_intensity_pct": None,
        }

    if acq_abs is None and gw_pos is None:
        return {
            "tag": "UNKNOWN",
            "acquisitions_cash_usd": None,
            "goodwill_usd": round(goodwill_usd, 2) if goodwill_usd is not None else None,
            "goodwill_delta_usd": gw_delta,
            "ma_intensity_pct": None,
        }

    ma_num = max(acq_abs or 0.0, gw_pos or 0.0)
    intensity = round((ma_num / prev_revenue_usd) * 100.0, 2)
    if intensity >= 15.0:
        tag = "HEAVY M&A"
    elif intensity >= 5.0:
        tag = "M&A-ASSISTED"
    else:
        tag = "ORGANIC"
    return {
        "tag": tag,
        "acquisitions_cash_usd": round(acq_abs, 2) if acq_abs is not None else None,
        "goodwill_usd": round(goodwill_usd, 2) if goodwill_usd is not None else None,
        "goodwill_delta_usd": gw_delta,
        "ma_intensity_pct": intensity,
    }


def classify_market_verdict(
    *,
    rev_surprise_pct: float | None,
    eps_surprise_pct: float | None,
    pe_yoy_pct: float | None,
    ps_yoy_pct: float | None,
) -> tuple[str, str]:
    """Classifies whether the market Rewarded or Punished the company's multiple vs. realized delivery."""
    # Determine delivery beat/miss signal
    beat = False
    miss = False
    if (rev_surprise_pct is not None and rev_surprise_pct >= 1.5) or (
        eps_surprise_pct is not None and eps_surprise_pct >= 3.0
    ):
        beat = True
    if (rev_surprise_pct is not None and rev_surprise_pct <= -1.5) or (
        eps_surprise_pct is not None and eps_surprise_pct <= -3.0
    ):
        miss = True
    # Prefer net revenue/EPS direction when mixed
    if beat and miss:
        rev_s = rev_surprise_pct or 0.0
        beat = rev_s >= 0
        miss = rev_s < 0

    # Determine multiple rerating direction (prefer P/S + P/E agreement, fallback to whichever is valid)
    mult_deltas = [d for d in (pe_yoy_pct, ps_yoy_pct) if d is not None and -90.0 <= d <= 300.0]
    if not mult_deltas:
        if beat:
            return "BEAT", "Beat consensus estimates"
        if miss:
            return "MISS", "Missed consensus estimates"
        return "INLINE", "In line with expectations"

    avg_mult_chg = sum(mult_deltas) / len(mult_deltas)
    expanded = avg_mult_chg >= 6.0
    compressed = avg_mult_chg <= -6.0

    if beat and expanded:
        return "REWARDED", f"Beat estimates & multiple expanded ({avg_mult_chg:+.0f}%)"
    if miss and compressed:
        return "PUNISHED", f"Missed estimates & multiple compressed ({avg_mult_chg:+.0f}%)"
    if beat and compressed:
        return "SHOW_ME", f"Beat estimates, yet multiple de-rated ({avg_mult_chg:+.0f}%)"
    if expanded and not beat:
        return "RERATED_AHEAD", f"Multiple expanded ({avg_mult_chg:+.0f}%) ahead of realized growth"
    if compressed and not miss:
        return "DERATED", f"Multiple compressed ({avg_mult_chg:+.0f}%) despite inline delivery"
    return "INLINE", "Delivery & valuation multiple roughly stable"


def extract_organic_disclosures(
    filings: list[dict[str, Any]],
    transcripts: list[dict[str, Any]],
    *,
    limit: int = 6,
) -> list[dict[str, str]]:
    """Extracts verified verbatim sentences mentioning organic revenue growth or acquisition contribution."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def _scan(text: str, date_str: str, source_lbl: str) -> None:
        if not text or len(out) >= limit:
            return
        for raw_sent in _SENTENCE_SPLIT_RE.split(text):
            if not _ORGANIC_MATCH_RE.search(raw_sent):
                continue
            sent = re.sub(r"\s+", " ", raw_sent).strip()
            if len(sent) < 30 or len(sent) > 360:
                continue
            if not _PCT_OR_DOLLAR_RE.search(sent):
                continue
            sig = sent[:70].lower()
            if sig in seen:
                continue
            seen.add(sig)
            kind = "M&A CONTRIBUTION" if re.search(r"acquisitions?\s+(?:contributed|added|accounted)|inorganic", sent, re.I) else "ORGANIC GROWTH"
            out.append(
                {
                    "date": date_str,
                    "source": source_lbl,
                    "kind": kind,
                    "excerpt": sent,
                }
            )
            if len(out) >= limit:
                return

    for t in transcripts:
        _scan(
            str(t.get("transcript_text") or ""),
            str(t.get("report_date") or ""),
            f"Q{t.get('fiscal_quarter')} {t.get('fiscal_year')} Call",
        )
    for f in filings:
        _scan(
            str(f.get("full_text") or ""),
            str(f.get("filing_date") or ""),
            f"SEC {f.get('form_type')}",
        )
    return out


def _derive_quarterly_rows(raw_rows: list[dict[str, Any]], fy_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Builds clean chronological quarterly series, deriving standalone Q4 = FY - (Q1+Q2+Q3) when missing."""
    # Filter to real quarterly rows with revenue or net income
    q_by_end: dict[date, dict[str, Any]] = {}
    for r in raw_rows:
        fp = str(r.get("fiscal_period") or "").upper()
        if fp not in ("Q1", "Q2", "Q3", "Q4"):
            continue
        if r.get("revenue_usd") is None and r.get("net_income_usd") is None:
            continue
        pe = r["period_end"]
        existing = q_by_end.get(pe)
        if existing is None or (existing.get("revenue_usd") is None and r.get("revenue_usd") is not None):
            q_by_end[pe] = dict(r)

    # Derive standalone Q4 for any FY lacking a Q4 row near fy.period_end
    for fy in fy_rows:
        fy_end: date = fy["period_end"]
        fy_rev = _safe_f(fy.get("revenue_usd"))
        if fy_rev is None or fy_rev <= 0:
            continue
        # Check if we already have a quarter within 20 days of fy_end
        has_q4 = any(abs((qe - fy_end).days) <= 20 for qe in q_by_end)
        if has_q4:
            continue
        # Find Q1, Q2, Q3 falling strictly within (fy_end - 335d .. fy_end - 35d)
        prior_qs = [
            q for qe, q in q_by_end.items()
            if (fy_end - timedelta(days=335)) <= qe <= (fy_end - timedelta(days=35))
            and _safe_f(q.get("revenue_usd")) is not None
        ]
        if len(prior_qs) == 3:
            q123_rev = sum(_safe_f(q.get("revenue_usd")) or 0.0 for q in prior_qs)
            q4_rev = fy_rev - q123_rev
            if q4_rev > 0 and q4_rev < fy_rev * 0.75:
                def _sub(col: str) -> float | None:
                    fv = _safe_f(fy.get(col))
                    vals = [_safe_f(q.get(col)) for q in prior_qs]
                    if fv is None or any(v is None for v in vals):
                        return None
                    return round(fv - sum(v for v in vals if v is not None), 2)

                q_by_end[fy_end] = {
                    "period_end": fy_end,
                    "fiscal_period": "Q4",
                    "form_type": "10-K (Q4)",
                    "revenue_usd": round(q4_rev, 2),
                    "gross_profit_usd": _sub("gross_profit_usd"),
                    "operating_income_usd": _sub("operating_income_usd"),
                    "rd_expense_usd": _sub("rd_expense_usd"),
                    "net_income_usd": _sub("net_income_usd"),
                    "eps_diluted": _sub("eps_diluted"),
                    "free_cash_flow_usd": _sub("free_cash_flow_usd"),
                    "cash_usd": _safe_f(fy.get("cash_usd")),
                    "total_debt_usd": _safe_f(fy.get("total_debt_usd")),
                    "shares_diluted": _safe_f(fy.get("shares_diluted")),
                    "goodwill_usd": _safe_f(fy.get("goodwill_usd")),
                    "acquisitions_cash_usd": _sub("acquisitions_cash_usd"),
                    "derived_q4": True,
                }

    return [q_by_end[k] for k in sorted(q_by_end.keys())][-32:]


def get_company_financials_analytics(
    db: Database,
    settings: Settings,
    ticker: str,
    *,
    enrich_ma_on_demand: bool = True,
) -> dict[str, Any] | None:
    """Builds 10Y GAAP + 3Y Forward + Closest-Peer Shadow Bands + Organic/M&A + Multiples & Delivery Scorecard."""
    sym = ticker.strip().upper()
    with db.connection() as conn:
        comp = conn.execute(
            """
            SELECT id, ticker, name, sector, industry, cik,
                   market_cap_usd::float8 AS market_cap_usd,
                   adv_usd_20d::float8 AS adv_usd_20d
            FROM companies
            WHERE ticker = %s
            """,
            (sym,),
        ).fetchone()
        if not comp:
            return None
        cid = int(comp["id"])
        cik = str(comp.get("cik") or "").strip()

        # Check if company_financials lacks goodwill_usd / acquisitions_cash_usd
        ma_check = conn.execute(
            """
            SELECT count(*) FILTER (WHERE goodwill_usd IS NOT NULL OR acquisitions_cash_usd IS NOT NULL) AS ma_rows,
                   count(*) AS tot_rows
            FROM company_financials
            WHERE company_id = %s
            """,
            (cid,),
        ).fetchone()

    # Fast on-demand XBRL Goodwill + Acquisition Cash enrichment (cached permanently in company_financials)
    if (
        enrich_ma_on_demand
        and cik
        and ma_check
        and int(ma_check["tot_rows"] or 0) > 0
        and int(ma_check["ma_rows"] or 0) == 0
    ):
        now_m = time.monotonic()
        if (now_m - _MA_ENRICH_COOLDOWN.get(sym, 0.0)) >= _MA_COOLDOWN_SEC:
            _MA_ENRICH_COOLDOWN[sym] = now_m
            try:
                from bfc.ingest.sec_warehouse import SecWarehouseIngestor

                SecWarehouseIngestor(settings, db).enrich_company_ma_xbrl(cid, cik, years=10)
            except Exception as exc:  # noqa: BLE001
                log.debug("On-demand M&A XBRL enrich skip %s: %s", sym, exc)

    with db.connection() as conn:
        # 1. Target company financials (all periods)
        fin_rows = conn.execute(
            """
            SELECT period_end, fiscal_period, form_type, filed_date,
                   revenue_usd::float8 AS revenue_usd,
                   gross_profit_usd::float8 AS gross_profit_usd,
                   operating_income_usd::float8 AS operating_income_usd,
                   rd_expense_usd::float8 AS rd_expense_usd,
                   net_income_usd::float8 AS net_income_usd,
                   eps_diluted::float8 AS eps_diluted,
                   cash_usd::float8 AS cash_usd,
                   total_debt_usd::float8 AS total_debt_usd,
                   operating_cf_usd::float8 AS operating_cf_usd,
                   free_cash_flow_usd::float8 AS free_cash_flow_usd,
                   shares_diluted::float8 AS shares_diluted,
                   goodwill_usd::float8 AS goodwill_usd,
                   acquisitions_cash_usd::float8 AS acquisitions_cash_usd
            FROM company_financials
            WHERE company_id = %s
            ORDER BY period_end ASC, (form_type IN ('10-K','20-F','40-F')) DESC
            """,
            (cid,),
        ).fetchall()

        # 2. Target analyst estimates + FMP historical ratios
        est_rows = conn.execute(
            """
            SELECT fiscal_date,
                   rev_low::float8 AS rev_low, rev_high::float8 AS rev_high, rev_avg::float8 AS rev_avg,
                   eps_low::float8 AS eps_low, eps_high::float8 AS eps_high, eps_avg::float8 AS eps_avg,
                   ebitda_avg::float8 AS ebitda_avg, num_analysts_eps, ratios_json
            FROM analyst_estimates_history
            WHERE company_id = %s
            ORDER BY fiscal_date ASC
            """,
            (cid,),
        ).fetchall()

        # 3. Target quarterly earnings surprises (expected vs realized)
        eh_rows = conn.execute(
            """
            SELECT reported_date, fiscal_quarter,
                   eps_actual::float8 AS eps_actual, eps_estimate::float8 AS eps_estimate,
                   eps_surprise_pct::float8 AS eps_surprise_pct,
                   rev_actual_usd::float8 AS rev_actual_usd, rev_estimate_usd::float8 AS rev_estimate_usd,
                   rev_surprise_pct::float8 AS rev_surprise_pct
            FROM earnings_history
            WHERE company_id = %s
            ORDER BY reported_date ASC
            """,
            (cid,),
        ).fetchall()

        # 4. Target monthly/daily closes from market_bars_1m (for period-end valuation multiples)
        px_rows = conn.execute(
            """
            SELECT ts::date AS d, last(close, ts)::float8 AS close
            FROM market_bars_1m
            WHERE company_id = %s
            GROUP BY 1
            ORDER BY 1 ASC
            """,
            (cid,),
        ).fetchall()

        # 5. Select up to 12 closest active peers (same industry -> fallback sector, closest market cap)
        target_mcap = max(1e6, float(comp.get("market_cap_usd") or comp.get("adv_usd_20d") or 1e9))
        log_target_mcap = math.log(target_mcap)

        def _fetch_peers(col_name: str, col_val: str | None) -> list[dict[str, Any]]:
            if not col_val:
                return []
            cands = conn.execute(
                f"""
                SELECT c.id, c.ticker, c.name, c.market_cap_usd::float8 AS mcap, c.adv_usd_20d::float8 AS adv
                FROM companies c
                WHERE c.is_active AND NOT c.is_etf
                  AND c.id <> %s
                  AND c.{col_name} = %s
                  AND EXISTS (
                      SELECT 1 FROM company_financials cf
                      WHERE cf.company_id = c.id AND cf.fiscal_period = 'FY' AND cf.revenue_usd IS NOT NULL
                  )
                """,
                (cid, col_val),
            ).fetchall()
            ranked = sorted(
                cands,
                key=lambda r: abs(math.log(max(1e6, float(r["mcap"] or r["adv"] or 1e9))) - log_target_mcap),
            )
            return [dict(r) for r in ranked[:12]]

        peer_basis = "industry"
        peer_label = str(comp.get("industry") or "")
        peers = _fetch_peers("industry", comp.get("industry"))
        if len(peers) < 3:
            peer_basis = "sector"
            peer_label = str(comp.get("sector") or "Peers")
            peers = _fetch_peers("sector", comp.get("sector"))

        peer_ids = [int(p["id"]) for p in peers]
        peer_fin_rows: list[dict[str, Any]] = []
        peer_est_rows: list[dict[str, Any]] = []
        if peer_ids:
            peer_fin_rows = conn.execute(
                """
                SELECT company_id, period_end, fiscal_period, form_type,
                       revenue_usd::float8 AS revenue_usd,
                       gross_profit_usd::float8 AS gross_profit_usd,
                       operating_income_usd::float8 AS operating_income_usd,
                       net_income_usd::float8 AS net_income_usd,
                       free_cash_flow_usd::float8 AS free_cash_flow_usd
                FROM company_financials
                WHERE company_id = ANY(%s)
                  AND fiscal_period = 'FY'
                  AND revenue_usd IS NOT NULL
                ORDER BY company_id ASC, period_end ASC
                """,
                (peer_ids,),
            ).fetchall()
            peer_est_rows = conn.execute(
                """
                SELECT company_id, fiscal_date, rev_avg::float8 AS rev_avg, ratios_json
                FROM analyst_estimates_history
                WHERE company_id = ANY(%s)
                ORDER BY company_id ASC, fiscal_date ASC
                """,
                (peer_ids,),
            ).fetchall()

        # 6. Recent filings & transcripts for verbatim Organic vs M&A disclosures
        ma_filings = conn.execute(
            """
            SELECT form_type, filing_date, left(full_text, 120000) AS full_text
            FROM sec_filings
            WHERE company_id = %s
              AND form_type IN ('10-K', '10-Q', '20-F', '40-F')
              AND full_text ~* 'organic (revenue|sales|net sales|growth)|acquisitions? (contributed|added|accounted)|inorganic'
            ORDER BY filing_date DESC
            LIMIT 4
            """,
            (cid,),
        ).fetchall()
        ma_transcripts = conn.execute(
            """
            SELECT fiscal_year, fiscal_quarter, report_date, left(transcript_text, 90000) AS transcript_text
            FROM earnings_transcripts
            WHERE company_id = %s
              AND transcript_text ~* 'organic (revenue|sales|growth)|acquisitions? (contributed|added)|inorganic'
            ORDER BY report_date DESC NULLS LAST
            LIMIT 4
            """,
            (cid,),
        ).fetchall()

    # Build fast nearest-date price lookup
    px_dates = [r["d"] for r in px_rows if r["close"] and float(r["close"]) > 0]
    px_vals = [float(r["close"]) for r in px_rows if r["close"] and float(r["close"]) > 0]
    spot_px = px_vals[-1] if px_vals else None

    def _price_near(target_d: date) -> float | None:
        if not px_dates:
            return None
        # Binary search for nearest date within 25 days
        lo, hi = 0, len(px_dates) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if px_dates[mid] < target_d:
                lo = mid + 1
            else:
                hi = mid
        best_idx = lo
        if lo > 0 and abs((px_dates[lo - 1] - target_d).days) < abs((px_dates[lo] - target_d).days):
            best_idx = lo - 1
        if abs((px_dates[best_idx] - target_d).days) <= 30:
            return px_vals[best_idx]
        return None

    # ---- Build Peer Shadow Bands by Calendar Year ----
    peer_metrics_by_yr: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    pf_by_co: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in peer_fin_rows:
        pf_by_co[int(r["company_id"])].append(dict(r))

    peer_latest_rev_by_co: dict[int, tuple[int, float]] = {}
    for pcid, rows in pf_by_co.items():
        # Dedupe one FY per year
        dedup: dict[int, dict[str, Any]] = {}
        for r in rows:
            yr = r["period_end"].year
            if yr not in dedup or (r["form_type"] in ("10-K", "20-F", "40-F")):
                dedup[yr] = r
        prev_rev = None
        for yr in sorted(dedup.keys()):
            r = dedup[yr]
            rev = _safe_f(r.get("revenue_usd"))
            if rev and rev > 0:
                peer_latest_rev_by_co[pcid] = (yr, rev)
            g_yoy = _yoy(rev, prev_rev)
            if g_yoy is not None:
                peer_metrics_by_yr[yr]["rev_yoy"].append(g_yoy)
            gm = _pct(_safe_f(r.get("gross_profit_usd")), rev, lo=-50.0, hi=100.0)
            om = _pct(_safe_f(r.get("operating_income_usd")), rev, lo=-100.0, hi=95.0)
            nm = _pct(_safe_f(r.get("net_income_usd")), rev, lo=-100.0, hi=95.0)
            fm = _pct(_safe_f(r.get("free_cash_flow_usd")), rev, lo=-100.0, hi=95.0)
            if gm is not None:
                peer_metrics_by_yr[yr]["gross_margin"].append(gm)
            if om is not None:
                peer_metrics_by_yr[yr]["op_margin"].append(om)
            if nm is not None:
                peer_metrics_by_yr[yr]["net_margin"].append(nm)
            if fm is not None:
                peer_metrics_by_yr[yr]["fcf_margin"].append(fm)
            if rev and rev > 0:
                prev_rev = rev

    # Peer multiples & forward rev growth from analyst_estimates_history
    pe_by_co: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in peer_est_rows:
        pe_by_co[int(r["company_id"])].append(dict(r))

    for pcid, erows in pe_by_co.items():
        prev_yr, prev_rev = peer_latest_rev_by_co.get(pcid, (0, 0.0))
        prev_est_rev: dict[int, float] = {}
        for er in erows:
            yr = er["fiscal_date"].year
            rj = er.get("ratios_json") or {}
            pe_v = _safe_f(rj.get("pe"))
            ps_v = _safe_f(rj.get("ps"))
            ev_eb = _safe_f(rj.get("ev_to_ebitda"))
            fcf_y = _safe_f(rj.get("fcf_yield"))
            if pe_v is not None and 1.0 <= pe_v <= 200.0:
                peer_metrics_by_yr[yr]["pe"].append(pe_v)
            if ps_v is not None and 0.1 <= ps_v <= 80.0:
                peer_metrics_by_yr[yr]["ps"].append(ps_v)
            if ev_eb is not None and 1.0 <= ev_eb <= 150.0:
                peer_metrics_by_yr[yr]["ev_to_ebitda"].append(ev_eb)
            if fcf_y is not None and -0.5 <= fcf_y <= 0.5:
                peer_metrics_by_yr[yr]["fcf_yield_pct"].append(fcf_y * 100.0)
            rev_avg = _safe_f(er.get("rev_avg"))
            if rev_avg and rev_avg > 0:
                prev_est_rev[yr] = rev_avg
                if yr > prev_yr:
                    base = prev_est_rev.get(yr - 1) or (prev_rev if yr == prev_yr + 1 else None)
                    fwd_g = _yoy(rev_avg, base)
                    if fwd_g is not None:
                        peer_metrics_by_yr[yr]["rev_yoy"].append(fwd_g)

    def _peer_band_for_year(yr: int) -> dict[str, Any]:
        pm = peer_metrics_by_yr.get(yr) or {}
        return {
            "rev_yoy": compute_peer_band(pm.get("rev_yoy", []), lo_clip=-80.0, hi_clip=250.0),
            "gross_margin": compute_peer_band(pm.get("gross_margin", []), lo_clip=-40.0, hi_clip=100.0),
            "op_margin": compute_peer_band(pm.get("op_margin", []), lo_clip=-80.0, hi_clip=90.0),
            "net_margin": compute_peer_band(pm.get("net_margin", []), lo_clip=-80.0, hi_clip=90.0),
            "fcf_margin": compute_peer_band(pm.get("fcf_margin", []), lo_clip=-80.0, hi_clip=90.0),
            "pe": compute_peer_band(pm.get("pe", []), lo_clip=1.0, hi_clip=180.0),
            "ps": compute_peer_band(pm.get("ps", []), lo_clip=0.1, hi_clip=60.0),
            "ev_to_ebitda": compute_peer_band(pm.get("ev_to_ebitda", []), lo_clip=1.0, hi_clip=120.0),
            "fcf_yield_pct": compute_peer_band(pm.get("fcf_yield_pct", []), lo_clip=-30.0, hi_clip=35.0),
        }

    # ---- Build Target Annual Series (10Y Historical FY + Up to 3Y Forward) ----
    fy_dedup: dict[int, dict[str, Any]] = {}
    for r in fin_rows:
        if str(r.get("fiscal_period") or "").upper() != "FY":
            continue
        if r.get("revenue_usd") is None and r.get("net_income_usd") is None:
            continue
        yr = r["period_end"].year
        cur = fy_dedup.get(yr)
        if cur is None or (r["form_type"] in ("10-K", "20-F", "40-F") and cur["form_type"] not in ("10-K", "20-F", "40-F")):
            fy_dedup[yr] = dict(r)
        elif cur is not None:
            # Merge any non-null fields (e.g. goodwill/acq or revenue from overlapping 10-K)
            for k, v in r.items():
                if cur.get(k) is None and v is not None:
                    cur[k] = v

    fy_list = [fy_dedup[y] for y in sorted(fy_dedup.keys())][-10:]

    # Map analyst_estimates_history rows by closest fiscal_date
    def _match_est(target_d: date) -> dict[str, Any] | None:
        best = None
        best_gap = 999
        for er in est_rows:
            gap = abs((er["fiscal_date"] - target_d).days)
            if gap <= 75 and gap < best_gap:
                best = dict(er)
                best_gap = gap
        # Also allow calendar-year ratios_json row (e.g. 2021-12-31 for FY2022 Jan end)
        if best is None:
            for er in est_rows:
                if er["fiscal_date"].year == target_d.year:
                    best = dict(er)
                    break
        return best

    annual_out: list[dict[str, Any]] = []
    prev_rev = None
    prev_eps = None
    prev_gw = None
    prev_pe = None
    prev_ps = None

    for r in fy_list:
        pe_d: date = r["period_end"]
        yr = pe_d.year
        rev = _safe_f(r.get("revenue_usd"))
        gp = _safe_f(r.get("gross_profit_usd"))
        op = _safe_f(r.get("operating_income_usd"))
        rd = _safe_f(r.get("rd_expense_usd"))
        ni = _safe_f(r.get("net_income_usd"))
        eps = _safe_f(r.get("eps_diluted"))
        fcf = _safe_f(r.get("free_cash_flow_usd"))
        cash = _safe_f(r.get("cash_usd"))
        debt = _safe_f(r.get("total_debt_usd"))
        shares = _safe_f(r.get("shares_diluted"))
        gw = _safe_f(r.get("goodwill_usd"))
        acq = _safe_f(r.get("acquisitions_cash_usd"))

        rev_yoy = _yoy(rev, prev_rev)
        eps_yoy = _yoy(eps, prev_eps) if (eps is not None and prev_eps is not None and prev_eps > 0) else None
        gm = _pct(gp, rev, lo=-50.0, hi=100.0)
        om = _pct(op, rev, lo=-100.0, hi=95.0)
        nm = _pct(ni, rev, lo=-100.0, hi=95.0)
        fm = _pct(fcf, rev, lo=-100.0, hi=95.0)
        rd_pct = _pct(rd, rev, lo=0.0, hi=100.0)

        # Organic vs M&A classification
        org_ma = classify_organic_ma(
            acquisitions_cash_usd=acq,
            goodwill_usd=gw,
            prev_goodwill_usd=prev_gw,
            prev_revenue_usd=prev_rev,
        )

        # Trading Multiples (FMP ratios_json primary -> market_bars_1m price × shares fallback)
        est = _match_est(pe_d)
        rj = (est.get("ratios_json") or {}) if est else {}
        pe_val = _safe_f(rj.get("pe"))
        ps_val = _safe_f(rj.get("ps"))
        ev_eb = _safe_f(rj.get("ev_to_ebitda"))
        fcf_y = _safe_f(rj.get("fcf_yield"))
        fcf_y_pct = round(fcf_y * 100.0, 2) if fcf_y is not None else None
        mcap_est = _safe_f(rj.get("market_cap"))
        mult_src = "fmp_ratios" if (pe_val is not None or ps_val is not None) else "computed_px"

        px_at = _price_near(pe_d)
        mcap_use = mcap_est
        if mcap_use is None and px_at and shares and shares > 0:
            mcap_use = px_at * shares
        elif mcap_use is None and px_at and spot_px and spot_px > 0 and comp.get("market_cap_usd"):
            mcap_use = float(comp["market_cap_usd"]) * (px_at / spot_px)

        if pe_val is None and mcap_use and ni and ni > 0:
            cand_pe = mcap_use / ni
            if 1.0 <= cand_pe <= 250.0:
                pe_val = round(cand_pe, 2)
        elif pe_val is not None:
            pe_val = round(pe_val, 2) if 0.5 <= pe_val <= 250.0 else None

        if ps_val is None and mcap_use and rev and rev > 0:
            cand_ps = mcap_use / rev
            if 0.05 <= cand_ps <= 120.0:
                ps_val = round(cand_ps, 2)
        elif ps_val is not None:
            ps_val = round(ps_val, 2) if 0.05 <= ps_val <= 120.0 else None

        ev_use = (mcap_use + (debt or 0.0) - (cash or 0.0)) if mcap_use else None
        ev_sales = round(ev_use / rev, 2) if (ev_use and ev_use > 0 and rev and rev > 0 and (ev_use / rev) <= 120.0) else ps_val
        ev_eb = round(ev_eb, 2) if (ev_eb is not None and 0.5 <= ev_eb <= 200.0) else None
        if fcf_y_pct is None and mcap_use and mcap_use > 0 and fcf is not None:
            cand_fy = (fcf / mcap_use) * 100.0
            if -50.0 <= cand_fy <= 50.0:
                fcf_y_pct = round(cand_fy, 2)

        pe_yoy = _yoy(pe_val, prev_pe, lo=-85.0, hi=300.0)
        ps_yoy = _yoy(ps_val, prev_ps, lo=-85.0, hi=300.0)

        # Expected vs. Realized Growth & Delivery Scorecard
        exp_rev = _safe_f(est.get("rev_avg")) if est else None
        exp_eps = _safe_f(est.get("eps_avg")) if est else None
        num_ana = int(est["num_analysts_eps"]) if (est and est.get("num_analysts_eps")) else None

        # Aggregate quarterly earnings_history inside this fiscal year for actual-vs-estimate surprises
        fy_eh = [
            e for e in eh_rows
            if (pe_d - timedelta(days=340)) <= e["reported_date"] <= (pe_d + timedelta(days=95))
        ]
        rev_surp: float | None = None
        eps_surp: float | None = None
        if fy_eh:
            r_surps = [_safe_f(e.get("rev_surprise_pct")) for e in fy_eh if _safe_f(e.get("rev_surprise_pct")) is not None]
            e_surps = [_safe_f(e.get("eps_surprise_pct")) for e in fy_eh if _safe_f(e.get("eps_surprise_pct")) is not None]
            if r_surps:
                rev_surp = round(sum(r_surps) / len(r_surps), 2)
            if e_surps:
                eps_surp = round(sum(e_surps) / len(e_surps), 2)

        if rev_surp is None and rev and exp_rev and exp_rev > 0:
            rev_surp = round(((rev / exp_rev) - 1.0) * 100.0, 2)
        if eps_surp is None and eps is not None and exp_eps and abs(exp_eps) > 0.05:
            eps_surp = round(((eps - exp_eps) / abs(exp_eps)) * 100.0, 2)

        exp_rev_growth = _yoy(exp_rev, prev_rev)
        if exp_rev_growth is None and rev_yoy is not None and rev_surp is not None:
            # Back-solve implied expected growth from realized YoY & surprise %
            exp_rev_growth = round(((1.0 + rev_yoy / 100.0) / max(0.2, 1.0 + rev_surp / 100.0) - 1.0) * 100.0, 2)

        verdict, verdict_note = classify_market_verdict(
            rev_surprise_pct=rev_surp,
            eps_surprise_pct=eps_surp,
            pe_yoy_pct=pe_yoy,
            ps_yoy_pct=ps_yoy,
        )

        annual_out.append(
            {
                "label": f"FY{str(yr)[-2:]}",
                "year": yr,
                "period_end": pe_d.isoformat(),
                "is_estimate": False,
                "form_type": r.get("form_type"),
                "revenue_usd": rev,
                "gross_profit_usd": gp,
                "operating_income_usd": op,
                "net_income_usd": ni,
                "free_cash_flow_usd": fcf,
                "eps_diluted": eps,
                "cash_usd": cash,
                "total_debt_usd": debt,
                "rev_yoy_pct": rev_yoy,
                "eps_yoy_pct": eps_yoy,
                "gross_margin_pct": gm,
                "op_margin_pct": om,
                "net_margin_pct": nm,
                "fcf_margin_pct": fm,
                "rd_pct_rev": rd_pct,
                "organic_ma": org_ma,
                "multiples": {
                    "pe": pe_val,
                    "ps": ps_val,
                    "ev_sales": ev_sales,
                    "ev_to_ebitda": ev_eb,
                    "fcf_yield_pct": fcf_y_pct,
                    "pe_yoy_pct": pe_yoy,
                    "ps_yoy_pct": ps_yoy,
                    "source": mult_src,
                },
                "delivery": {
                    "expected_rev_usd": exp_rev,
                    "expected_rev_growth_pct": exp_rev_growth,
                    "realized_rev_growth_pct": rev_yoy,
                    "rev_surprise_pct": rev_surp,
                    "expected_eps": exp_eps,
                    "eps_surprise_pct": eps_surp,
                    "num_analysts": num_ana,
                    "market_verdict": verdict,
                    "verdict_note": verdict_note,
                },
                "peer_band": _peer_band_for_year(yr),
            }
        )

        if rev and rev > 0:
            prev_rev = rev
        if eps is not None:
            prev_eps = eps
        if gw is not None:
            prev_gw = gw
        if pe_val is not None:
            prev_pe = pe_val
        if ps_val is not None:
            prev_ps = ps_val

    # Append up to 3 Forward Consensus Projection Years (FY+1E .. FY+3E)
    last_actual_d = fy_list[-1]["period_end"] if fy_list else date.today()
    latest_cash = _safe_f(fy_list[-1].get("cash_usd")) if fy_list else 0.0
    latest_debt = _safe_f(fy_list[-1].get("total_debt_usd")) if fy_list else 0.0
    cur_mcap = float(comp.get("market_cap_usd") or 0.0)
    if cur_mcap <= 0 and spot_px and fy_list and _safe_f(fy_list[-1].get("shares_diluted")):
        cur_mcap = spot_px * float(fy_list[-1]["shares_diluted"])
    cur_ev = (cur_mcap + (latest_debt or 0.0) - (latest_cash or 0.0)) if cur_mcap > 0 else None

    fwd_rows = [
        dict(er) for er in est_rows
        if er["fiscal_date"] > (last_actual_d + timedelta(days=60))
        and (_safe_f(er.get("rev_avg")) is not None or _safe_f(er.get("eps_avg")) is not None)
    ][:3]

    for er in fwd_rows:
        fd: date = er["fiscal_date"]
        yr = fd.year
        rev_e = _safe_f(er.get("rev_avg"))
        eps_e = _safe_f(er.get("eps_avg"))
        ebitda_e = _safe_f(er.get("ebitda_avg"))
        rev_yoy = _yoy(rev_e, prev_rev)
        eps_yoy = _yoy(eps_e, prev_eps) if (eps_e is not None and prev_eps is not None and prev_eps > 0) else None
        ebitda_margin = _pct(ebitda_e, rev_e, lo=-50.0, hi=95.0)

        fwd_pe = round(spot_px / eps_e, 2) if (spot_px and eps_e and eps_e > 0 and 0.5 <= (spot_px / eps_e) <= 250.0) else None
        fwd_ps = round(cur_mcap / rev_e, 2) if (cur_mcap > 0 and rev_e and rev_e > 0 and (cur_mcap / rev_e) <= 120.0) else None
        fwd_ev_s = round(cur_ev / rev_e, 2) if (cur_ev and cur_ev > 0 and rev_e and rev_e > 0 and (cur_ev / rev_e) <= 120.0) else fwd_ps
        fwd_ev_eb = round(cur_ev / ebitda_e, 2) if (cur_ev and cur_ev > 0 and ebitda_e and ebitda_e > 0 and (cur_ev / ebitda_e) <= 150.0) else None

        annual_out.append(
            {
                "label": f"FY{str(yr)[-2:]}E",
                "year": yr,
                "period_end": fd.isoformat(),
                "is_estimate": True,
                "form_type": "Street Est",
                "revenue_usd": rev_e,
                "rev_low_usd": _safe_f(er.get("rev_low")),
                "rev_high_usd": _safe_f(er.get("rev_high")),
                "gross_profit_usd": None,
                "operating_income_usd": None,
                "net_income_usd": None,
                "free_cash_flow_usd": None,
                "ebitda_est_usd": ebitda_e,
                "eps_diluted": eps_e,
                "eps_low": _safe_f(er.get("eps_low")),
                "eps_high": _safe_f(er.get("eps_high")),
                "rev_yoy_pct": rev_yoy,
                "eps_yoy_pct": eps_yoy,
                "gross_margin_pct": None,
                "op_margin_pct": None,
                "ebitda_margin_pct": ebitda_margin,
                "net_margin_pct": None,
                "fcf_margin_pct": None,
                "organic_ma": {"tag": "ESTIMATE", "acquisitions_cash_usd": None, "goodwill_usd": None, "goodwill_delta_usd": None, "ma_intensity_pct": None},
                "multiples": {
                    "pe": fwd_pe,
                    "ps": fwd_ps,
                    "ev_sales": fwd_ev_s,
                    "ev_to_ebitda": fwd_ev_eb,
                    "fcf_yield_pct": None,
                    "pe_yoy_pct": _yoy(fwd_pe, prev_pe, lo=-85.0, hi=300.0),
                    "ps_yoy_pct": _yoy(fwd_ps, prev_ps, lo=-85.0, hi=300.0),
                    "source": "forward_consensus",
                },
                "delivery": {
                    "expected_rev_usd": rev_e,
                    "expected_rev_growth_pct": rev_yoy,
                    "realized_rev_growth_pct": None,
                    "rev_surprise_pct": None,
                    "expected_eps": eps_e,
                    "eps_surprise_pct": None,
                    "num_analysts": int(er["num_analysts_eps"]) if er.get("num_analysts_eps") else None,
                    "market_verdict": "FWD_EST",
                    "verdict_note": f"Consensus estimate ({er.get('num_analysts_eps') or '?'} analysts)",
                },
                "peer_band": _peer_band_for_year(yr),
            }
        )
        if rev_e and rev_e > 0:
            prev_rev = rev_e
        if eps_e is not None:
            prev_eps = eps_e
        if fwd_pe is not None:
            prev_pe = fwd_pe
        if fwd_ps is not None:
            prev_ps = fwd_ps

    # ---- Build Quarterly Series (up to 32 quarters incl. derived Q4) ----
    q_raw = _derive_quarterly_rows([dict(r) for r in fin_rows], fy_list)
    quarterly_out: list[dict[str, Any]] = []
    for idx, q in enumerate(q_raw):
        qd: date = q["period_end"]
        yr = qd.year
        rev = _safe_f(q.get("revenue_usd"))
        gp = _safe_f(q.get("gross_profit_usd"))
        op = _safe_f(q.get("operating_income_usd"))
        ni = _safe_f(q.get("net_income_usd"))
        fcf = _safe_f(q.get("free_cash_flow_usd"))
        eps = _safe_f(q.get("eps_diluted"))
        shares = _safe_f(q.get("shares_diluted"))

        # YoY vs quarter ~365d prior
        prior_q = None
        for prev_candidate in reversed(q_raw[:idx]):
            gap = (qd - prev_candidate["period_end"]).days
            if 330 <= gap <= 400:
                prior_q = prev_candidate
                break
        rev_yoy = _yoy(rev, _safe_f(prior_q.get("revenue_usd")) if prior_q else None)

        # Trailing 4Q sum for quarterly P/S & P/E
        t4_revs = [_safe_f(x.get("revenue_usd")) for x in q_raw[max(0, idx - 3) : idx + 1]]
        t4_nis = [_safe_f(x.get("net_income_usd")) for x in q_raw[max(0, idx - 3) : idx + 1]]
        ttm_rev = sum(v for v in t4_revs if v is not None) if len(t4_revs) == 4 and all(v is not None for v in t4_revs) else None
        ttm_ni = sum(v for v in t4_nis if v is not None) if len(t4_nis) == 4 and all(v is not None for v in t4_nis) else None

        px_q = _price_near(qd)
        mcap_q = (px_q * shares) if (px_q and shares and shares > 0) else (
            (cur_mcap * (px_q / spot_px)) if (px_q and spot_px and spot_px > 0 and cur_mcap > 0) else None
        )
        q_pe = round(mcap_q / ttm_ni, 2) if (mcap_q and ttm_ni and ttm_ni > 0 and 1.0 <= (mcap_q / ttm_ni) <= 250.0) else None
        q_ps = round(mcap_q / ttm_rev, 2) if (mcap_q and ttm_rev and ttm_rev > 0 and 0.05 <= (mcap_q / ttm_rev) <= 120.0) else None

        # Match quarterly surprise from earnings_history (reported_date within qd .. qd + 95d)
        eh_hit = None
        for e in eh_rows:
            if (qd - timedelta(days=5)) <= e["reported_date"] <= (qd + timedelta(days=95)):
                eh_hit = e
                break

        quarterly_out.append(
            {
                "label": f"{q['fiscal_period']}'{str(yr)[-2:]}",
                "year": yr,
                "period_end": qd.isoformat(),
                "is_estimate": False,
                "form_type": q.get("form_type"),
                "derived_q4": bool(q.get("derived_q4")),
                "revenue_usd": rev,
                "gross_profit_usd": gp,
                "operating_income_usd": op,
                "net_income_usd": ni,
                "free_cash_flow_usd": fcf,
                "eps_diluted": eps,
                "rev_yoy_pct": rev_yoy,
                "gross_margin_pct": _pct(gp, rev, lo=-50.0, hi=100.0),
                "op_margin_pct": _pct(op, rev, lo=-100.0, hi=95.0),
                "net_margin_pct": _pct(ni, rev, lo=-100.0, hi=95.0),
                "fcf_margin_pct": _pct(fcf, rev, lo=-100.0, hi=95.0),
                "multiples": {"pe": q_pe, "ps": q_ps, "ev_sales": q_ps, "ev_to_ebitda": None, "fcf_yield_pct": None},
                "delivery": {
                    "rev_surprise_pct": _safe_f(eh_hit.get("rev_surprise_pct")) if eh_hit else None,
                    "eps_surprise_pct": _safe_f(eh_hit.get("eps_surprise_pct")) if eh_hit else None,
                    "expected_rev_usd": _safe_f(eh_hit.get("rev_estimate_usd")) if eh_hit else None,
                    "expected_eps": _safe_f(eh_hit.get("eps_estimate")) if eh_hit else None,
                    "market_verdict": (
                        "REWARDED" if (eh_hit and (_safe_f(eh_hit.get("eps_surprise_pct")) or 0) >= 2.0)
                        else ("PUNISHED" if (eh_hit and (_safe_f(eh_hit.get("eps_surprise_pct")) or 0) <= -2.0) else "INLINE")
                    ),
                },
                "peer_band": _peer_band_for_year(yr),
            }
        )

    # ---- Summary Benchmarks: Latest vs. Own 10Y Median vs. Peer Median ----
    hist_ann = [a for a in annual_out if not a["is_estimate"]]

    def _med(vals: list[float | None]) -> float | None:
        clean = sorted(v for v in vals if v is not None)
        return round(_quantile(clean, 0.5), 2) if clean else None

    latest_a = hist_ann[-1] if hist_ann else None
    latest_pb = latest_a["peer_band"] if latest_a else {}

    ma_years = [a["label"] for a in hist_ann if a["organic_ma"]["tag"] in ("M&A-ASSISTED", "HEAVY M&A")]
    org_years = [a["label"] for a in hist_ann if a["organic_ma"]["tag"] == "ORGANIC"]
    rewarded_n = sum(1 for a in hist_ann if a["delivery"]["market_verdict"] == "REWARDED")
    punished_n = sum(1 for a in hist_ann if a["delivery"]["market_verdict"] == "PUNISHED")
    showme_n = sum(1 for a in hist_ann if a["delivery"]["market_verdict"] == "SHOW_ME")
    beat_n = sum(
        1 for a in hist_ann
        if (a["delivery"]["rev_surprise_pct"] is not None and a["delivery"]["rev_surprise_pct"] > 0)
        or (a["delivery"]["eps_surprise_pct"] is not None and a["delivery"]["eps_surprise_pct"] > 0)
    )
    surp_tot = sum(
        1 for a in hist_ann
        if a["delivery"]["rev_surprise_pct"] is not None or a["delivery"]["eps_surprise_pct"] is not None
    )

    disclosures = extract_organic_disclosures([dict(f) for f in ma_filings], [dict(t) for t in ma_transcripts])

    consensus_hurdle = None
    try:
        from bfc.ops.consensus_hurdle import build_company_consensus_hurdle

        with db.connection() as hconn:
            consensus_hurdle = build_company_consensus_hurdle(hconn, cid)
    except Exception:  # noqa: BLE001
        consensus_hurdle = None

    return {
        "company": {
            "ticker": comp["ticker"],
            "name": comp["name"],
            "sector": comp["sector"],
            "industry": comp["industry"],
            "spot_px": round(spot_px, 2) if spot_px is not None else None,
            "market_cap_usd": round(cur_mcap, 0) if cur_mcap > 0 else None,
        },
        "peers": {
            "basis": peer_basis,
            "label": peer_label,
            "count": len(peers),
            "tickers": [p["ticker"] for p in peers],
        },
        "summary": {
            "years_actual": len(hist_ann),
            "years_forward": len(fwd_rows),
            "quarters_count": len(quarterly_out),
            "latest_rev_yoy": latest_a["rev_yoy_pct"] if latest_a else None,
            "own_10y_med_rev_yoy": _med([a["rev_yoy_pct"] for a in hist_ann]),
            "peer_med_rev_yoy": latest_pb.get("rev_yoy", {}).get("median") if latest_pb.get("rev_yoy") else None,
            "latest_gross_margin": latest_a["gross_margin_pct"] if latest_a else None,
            "own_10y_med_gross_margin": _med([a["gross_margin_pct"] for a in hist_ann]),
            "peer_med_gross_margin": latest_pb.get("gross_margin", {}).get("median") if latest_pb.get("gross_margin") else None,
            "latest_op_margin": latest_a["op_margin_pct"] if latest_a else None,
            "own_10y_med_op_margin": _med([a["op_margin_pct"] for a in hist_ann]),
            "peer_med_op_margin": latest_pb.get("op_margin", {}).get("median") if latest_pb.get("op_margin") else None,
            "latest_fcf_margin": latest_a["fcf_margin_pct"] if latest_a else None,
            "own_10y_med_fcf_margin": _med([a["fcf_margin_pct"] for a in hist_ann]),
            "peer_med_fcf_margin": latest_pb.get("fcf_margin", {}).get("median") if latest_pb.get("fcf_margin") else None,
            "latest_pe": latest_a["multiples"]["pe"] if latest_a else None,
            "own_10y_med_pe": _med([a["multiples"]["pe"] for a in hist_ann]),
            "peer_med_pe": latest_pb.get("pe", {}).get("median") if latest_pb.get("pe") else None,
            "latest_ps": latest_a["multiples"]["ps"] if latest_a else None,
            "own_10y_med_ps": _med([a["multiples"]["ps"] for a in hist_ann]),
            "peer_med_ps": latest_pb.get("ps", {}).get("median") if latest_pb.get("ps") else None,
            "ma_years": ma_years,
            "organic_years_count": len(org_years),
            "growth_profile": (
                "ACQUISITIVE / M&A-DRIVEN" if len(ma_years) >= 3
                else ("HYBRID (ORGANIC + BOLT-ON M&A)" if len(ma_years) >= 1
                else ("PRIMARILY ORGANIC" if len(org_years) >= 2 else "INSUFFICIENT M&A DATA"))
            ),
            "delivery_scorecard": {
                "beats": beat_n,
                "scored_years": surp_tot,
                "rewarded": rewarded_n,
                "punished": punished_n,
                "show_me": showme_n,
            },
        },
        "annual": annual_out,
        "quarterly": quarterly_out,
        "organic_disclosures": disclosures,
        "consensus_hurdle": consensus_hurdle,
    }
