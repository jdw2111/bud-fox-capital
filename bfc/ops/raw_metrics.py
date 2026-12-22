"""Real-Time Raw Metrics, Float %, Lockup/Unlock Supply & Institutional KPIs Engine.

Combines:
  - Live SIP spot price (real-time Market Cap = live_spot * shares_outstanding; EV = mcap + debt - cash)
  - FMP Stable API (`shares-float`, `profile`, `ratios-ttm`, `key-metrics-ttm`) with 15-min Redis cache
  - Postgres warehouse (`company_financials` dilution/SBC/balance sheet, `sec_filings` S-1/S-3/424B/144,
    `insider_transactions`, `finra_short_volume_daily`, `options_surface_daily`, Yahoo short snapshot)
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

log = logging.getLogger("bfc.ops.raw_metrics")

FMP_STABLE = "https://financialmodelingprep.com/stable"
CACHE_TTL_SEC = 900  # 15 min cache for FMP TTM ratios & float (live spot & mcap ALWAYS recomputed fresh!)


def _safe_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
        return None if (f != f) else f  # guard NaN
    except (TypeError, ValueError):
        return None


def _pct_from_ratio(v: Any, digits: int = 2) -> float | None:
    f = _safe_float(v)
    return round(f * 100.0, digits) if f is not None else None


def _fetch_fmp_raw_bundle(symbol: str, api_key: str) -> dict[str, Any]:
    """Fetches FMP shares-float, profile, ratios-ttm, and key-metrics-ttm in parallel."""
    if not api_key:
        return {}
    endpoints = {
        "shares_float": f"{FMP_STABLE}/shares-float",
        "profile": f"{FMP_STABLE}/profile",
        "ratios_ttm": f"{FMP_STABLE}/ratios-ttm",
        "key_metrics_ttm": f"{FMP_STABLE}/key-metrics-ttm",
    }

    def _one(key: str, url: str) -> tuple[str, dict[str, Any]]:
        try:
            with httpx.Client(timeout=8.0) as client:
                r = client.get(url, params={"symbol": symbol, "apikey": api_key})
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, list) and data and isinstance(data[0], dict):
                        return key, data[0]
                    if isinstance(data, dict):
                        return key, data
        except Exception as exc:  # noqa: BLE001
            log.debug("FMP %s failed for %s: %s", key, symbol, exc)
        return key, {}

    out: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for k, val in pool.map(lambda kv: _one(kv[0], kv[1]), endpoints.items()):
            out[k] = val
    out["_fetched_at"] = datetime.now(timezone.utc).isoformat()
    return out


def compute_lockup_status(ipo_date_str: str | None, *, today: date | None = None) -> dict[str, Any] | None:
    """Computes standard 180-day post-IPO lockup window and active unlock watch status."""
    if not ipo_date_str:
        return None
    try:
        ipo_dt = date.fromisoformat(str(ipo_date_str)[:10])
    except ValueError:
        return None
    ref = today or date.today()
    days_since_ipo = (ref - ipo_dt).days
    lockup_180_dt = ipo_dt + timedelta(days=180)
    days_to_lockup = (lockup_180_dt - ref).days

    if days_since_ipo > 730:
        status = "seasoned"
        label = f"Seasoned Public Co (IPO {ipo_dt.isoformat()})"
    elif days_to_lockup > 0:
        status = "pre_lockup"
        label = f"180D Lockup Expiry in {days_to_lockup}d ({lockup_180_dt.isoformat()})"
    elif days_to_lockup >= -90:
        status = "active_unlock_window"
        label = f"Post-Lockup Unlock Window ({abs(days_to_lockup)}d since {lockup_180_dt.isoformat()})"
    else:
        status = "post_lockup"
        label = f"Lockup Expired {lockup_180_dt.isoformat()} ({abs(days_to_lockup)}d ago)"

    return {
        "ipo_date": ipo_dt.isoformat(),
        "days_since_ipo": days_since_ipo,
        "lockup_180_date": lockup_180_dt.isoformat(),
        "days_to_lockup_180": days_to_lockup,
        "status": status,
        "label": label,
    }


def fetch_company_raw_metrics(
    db: Database,
    settings: Settings,
    ticker: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Returns real-time market cap, float %, unlock/dilution tracker, and complete institutional raw KPIs."""
    sym = ticker.strip().upper()
    with db.connection() as conn:
        comp = conn.execute(
            """
            SELECT id, ticker, name, sector, industry, cik, is_etf,
                   market_cap_usd::float8 AS stored_mcap_usd,
                   adv_usd_20d::float8 AS adv_usd_20d
            FROM companies
            WHERE ticker = %s
            """,
            (sym,),
        ).fetchone()
        if not comp:
            raise ValueError(f"Ticker '{sym}' not found")
        cid = int(comp["id"])
        is_crypto = (comp.get("sector") or "") == "Crypto"

        # Latest bar price
        bar = conn.execute(
            """
            SELECT close::float8 AS close, volume::float8 AS volume, ts
            FROM market_bars_1m
            WHERE company_id = %s
            ORDER BY ts DESC LIMIT 1
            """,
            (cid,),
        ).fetchone()

        # Latest Yahoo enrichment snapshot (short interest, insider %, inst %, targets)
        y_snap = conn.execute(
            """
            SELECT payload, as_of_ts
            FROM evidence_snapshots
            WHERE company_id = %s AND snapshot_kind = 'fundamentals_short_news'
            ORDER BY as_of_ts DESC LIMIT 1
            """,
            (cid,),
        ).fetchone()

        # Latest EDGAR cash/debt/runway snapshot
        ed_snap = conn.execute(
            """
            SELECT payload, as_of_ts
            FROM evidence_snapshots
            WHERE company_id = %s AND snapshot_kind = 'filing_excerpt'
            ORDER BY as_of_ts DESC LIMIT 1
            """,
            (cid,),
        ).fetchone()

        # Recent quarterly/annual financials for share count dilution & balance sheet
        fins = conn.execute(
            """
            SELECT period_end, fiscal_period, form_type,
                   revenue_usd::float8 AS revenue_usd,
                   gross_profit_usd::float8 AS gross_profit_usd,
                   operating_income_usd::float8 AS operating_income_usd,
                   net_income_usd::float8 AS net_income_usd,
                   cash_usd::float8 AS cash_usd,
                   total_debt_usd::float8 AS total_debt_usd,
                   shareholders_equity_usd::float8 AS shareholders_equity_usd,
                   operating_cf_usd::float8 AS operating_cf_usd,
                   free_cash_flow_usd::float8 AS free_cash_flow_usd,
                   shares_diluted::float8 AS shares_diluted
            FROM company_financials
            WHERE company_id = %s
            ORDER BY period_end DESC
            LIMIT 12
            """,
            (cid,),
        ).fetchall()

        # Unlock & equity supply SEC filings (S-1, S-3, 424B, 144, 13D/G, 8-K)
        supply_filings = conn.execute(
            """
            SELECT form_type, filing_date, accession_number, source_url
            FROM sec_filings
            WHERE company_id = %s
              AND (form_type LIKE 'S-1%%' OR form_type LIKE 'S-3%%' OR form_type LIKE '424B%%'
                   OR form_type IN ('144', '13D', '13D/A', '13G', '8-K', '10-K', '10-Q'))
            ORDER BY filing_date DESC
            LIMIT 14
            """,
            (cid,),
        ).fetchall()

        # 90-day insider buys vs sells (Form 4)
        ins_agg = conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE tx_code = 'P')::int AS buy_cnt,
                   COALESCE(SUM(dollar_value_usd) FILTER (WHERE tx_code = 'P'), 0)::float8 AS buy_usd,
                   COUNT(*) FILTER (WHERE tx_code = 'S')::int AS sell_cnt,
                   COALESCE(SUM(dollar_value_usd) FILTER (WHERE tx_code = 'S'), 0)::float8 AS sell_usd
            FROM insider_transactions
            WHERE company_id = %s AND transaction_date >= CURRENT_DATE - INTERVAL '90 days'
            """,
            (cid,),
        ).fetchone()

        # FINRA dark-pool / off-exchange short volume
        finra = conn.execute(
            """
            SELECT trade_date, short_vol_ratio_pct::float8 AS short_vol_ratio_pct,
                   ratio_20d_avg::float8 AS ratio_20d_avg,
                   ratio_zscore::float8 AS ratio_zscore,
                   total_volume::bigint AS total_volume
            FROM finra_short_volume_daily
            WHERE company_id = %s
            ORDER BY trade_date DESC LIMIT 1
            """,
            (cid,),
        ).fetchone()

        # Options vol surface (IV30, IVR, P/C ratio, total OI)
        opt_surf = conn.execute(
            """
            SELECT trade_date, iv30::float8 AS iv30, iv60::float8 AS iv60,
                   iv_rank_252d::float8 AS iv_rank_252d,
                   term_slope::float8 AS term_slope,
                   skew_25d::float8 AS skew_25d,
                   put_call_vol_ratio::float8 AS put_call_vol_ratio,
                   total_call_oi, total_put_oi
            FROM options_surface_daily
            WHERE company_id = %s
            ORDER BY trade_date DESC LIMIT 1
            """,
            (cid,),
        ).fetchone()

    # Live SIP quote for real-time Market Cap & EV
    live_spot = float(bar["close"]) if (bar and bar.get("close")) else None
    live_quote_source = "timescaledb_bar"
    live_quote_ts = bar["ts"].isoformat() if (bar and bar.get("ts")) else None
    if not is_crypto:
        try:
            from bfc.ops.alpaca_market_data import (
                fetch_live_equity_quotes,
                resolve_platform_market_data_credentials,
            )

            ak, asec = resolve_platform_market_data_credentials(settings)
            if ak and asec:
                qmap, feed_used = fetch_live_equity_quotes(ak, asec, [sym], prefer_sip=True)
                q = qmap.get(sym)
                px_q = _safe_float((q or {}).get("mark_px") or (q or {}).get("price") or (q or {}).get("last_price"))
                if px_q and px_q > 0:
                    live_spot = px_q
                    live_quote_source = f"alpaca_{feed_used or 'sip'}"
                    live_quote_ts = (q or {}).get("quote_ts") or (q or {}).get("timestamp") or datetime.now(timezone.utc).isoformat()
        except Exception:
            pass

    # FMP bundle with 15-min Redis cache
    fmp_bundle: dict[str, Any] = {}
    if not is_crypto and settings.fmp_api_key:
        r_client = None
        cache_key = f"bfc:raw_metrics:{sym}:v1"
        try:
            import redis

            r_client = redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=1.5)
            if not force_refresh:
                cached = r_client.get(cache_key)
                if cached:
                    fmp_bundle = json.loads(cached)
        except Exception:
            r_client = None

        if not fmp_bundle:
            fmp_bundle = _fetch_fmp_raw_bundle(sym, settings.fmp_api_key)
            if fmp_bundle and r_client is not None:
                try:
                    r_client.setex(cache_key, CACHE_TTL_SEC, json.dumps(fmp_bundle, default=str))
                except Exception:
                    pass

    sf_fmp = fmp_bundle.get("shares_float") or {}
    prof = fmp_bundle.get("profile") or {}
    ratios = fmp_bundle.get("ratios_ttm") or {}
    km = fmp_bundle.get("key_metrics_ttm") or {}

    y_pl = (y_snap["payload"] if (y_snap and isinstance(y_snap.get("payload"), dict)) else {})
    y_fund = y_pl.get("fundamentals_and_estimates") or {}
    y_short = y_pl.get("short_interest") or {}
    ed_pl = (ed_snap["payload"] if (ed_snap and isinstance(ed_snap.get("payload"), dict)) else {})

    # Fallback spot from FMP profile if needed
    if not live_spot and prof.get("price"):
        live_spot = _safe_float(prof.get("price"))
        live_quote_source = "fmp_profile"

    # Shares Outstanding, Float Shares, Free Float %, Locked/Restricted Overhang
    # Guard dual-class IPOs (e.g. ANT) where shares-float reports only Class A shares while profile.marketCap reflects all classes!
    latest_fin = dict(fins[0]) if fins else {}
    sf_shares_out = _safe_float(sf_fmp.get("outstandingShares"))
    prof_mc = _safe_float(prof.get("marketCap"))
    prof_px = _safe_float(prof.get("price"))
    prof_implied_shares = round(prof_mc / prof_px) if (prof_mc and prof_px and prof_px > 0) else None

    shares_out = sf_shares_out or _safe_float(latest_fin.get("shares_diluted"))
    dual_class_adjusted = False
    if prof_implied_shares and (not shares_out or prof_implied_shares > shares_out * 1.15):
        shares_out = prof_implied_shares
        dual_class_adjusted = True
    if not shares_out and live_spot and comp.get("stored_mcap_usd"):
        base_mc = _safe_float(comp.get("stored_mcap_usd"))
        if base_mc and live_spot > 0:
            shares_out = round(base_mc / live_spot)

    float_shares = _safe_float(sf_fmp.get("floatShares")) or _safe_float(y_short.get("float_shares"))
    if dual_class_adjusted and float_shares and shares_out and shares_out > 0:
        free_float_pct = round(min(100.0, (float_shares / shares_out) * 100.0), 2)
    else:
        free_float_pct = _safe_float(sf_fmp.get("freeFloat"))
        if free_float_pct is None and float_shares and shares_out and shares_out > 0:
            free_float_pct = round(min(100.0, (float_shares / shares_out) * 100.0), 2)
        elif free_float_pct is not None:
            free_float_pct = round(min(100.0, max(0.0, free_float_pct)), 2)

    locked_shares = max(0.0, shares_out - float_shares) if (shares_out and float_shares) else None
    locked_pct = round(max(0.0, 100.0 - free_float_pct), 2) if free_float_pct is not None else None
    locked_overhang_usd = round(locked_shares * live_spot, 0) if (locked_shares is not None and live_spot) else None
    float_mcap_usd = round(float_shares * live_spot, 0) if (float_shares is not None and live_spot) else None

    # Real-Time Market Cap & Enterprise Value!
    rt_mcap = (
        round(live_spot * shares_out, 0)
        if (live_spot and shares_out and shares_out > 0)
        else (_safe_float(prof.get("marketCap")) or _safe_float(comp.get("stored_mcap_usd")))
    )
    cash_usd = _safe_float(latest_fin.get("cash_usd")) or _safe_float(ed_pl.get("cash_usd"))
    debt_usd = _safe_float(latest_fin.get("total_debt_usd")) or _safe_float(ed_pl.get("total_debt_usd"))
    net_cash_usd = (cash_usd - debt_usd) if (cash_usd is not None and debt_usd is not None) else None

    rt_ev = (
        round(rt_mcap + debt_usd - cash_usd, 0)
        if (rt_mcap is not None and debt_usd is not None and cash_usd is not None)
        else (_safe_float(km.get("enterpriseValueTTM")) or _safe_float(y_fund.get("enterprise_value")))
    )

    # Historical diluted share count dilution trajectory from company_financials
    share_history: list[dict[str, Any]] = []
    for f in reversed(fins):
        if f.get("shares_diluted") and float(f["shares_diluted"]) > 0:
            share_history.append({
                "period_end": str(f["period_end"]),
                "fiscal_period": f.get("fiscal_period") or "",
                "shares": float(f["shares_diluted"]),
            })
    dilution_yoy_pct: float | None = None
    if len(share_history) >= 2:
        newest = share_history[-1]["shares"]
        # Compare against ~4 quarters ago if available, else earliest
        ref_idx = max(0, len(share_history) - 5)
        older = share_history[ref_idx]["shares"]
        if older > 0:
            dilution_yoy_pct = round(((newest / older) - 1.0) * 100.0, 2)

    lockup_info = compute_lockup_status(prof.get("ipoDate"))

    vol_today = _safe_float(prof.get("volume")) or (float(bar["volume"]) if (bar and bar.get("volume")) else None)
    vol_avg = _safe_float(prof.get("averageVolume"))
    rel_vol = round(vol_today / vol_avg, 2) if (vol_today and vol_avg and vol_avg > 0) else None
    float_turnover_pct = round((vol_today / float_shares) * 100.0, 2) if (vol_today and float_shares and float_shares > 0) else None

    # Short % of float (prefer Yahoo / FMP; cross-check shares_short / float_shares)
    shares_short = _safe_float(y_short.get("shares_short"))
    short_pct_float = _pct_from_ratio(y_short.get("short_pct_of_float"), 2)
    if shares_short and float_shares and float_shares > 0:
        # True short % of actual FMP free float!
        short_pct_true_float = round((shares_short / float_shares) * 100.0, 2)
    else:
        short_pct_true_float = short_pct_float

    return {
        "ticker": sym,
        "name": comp["name"],
        "sector": comp["sector"],
        "industry": prof.get("industry") or comp["industry"],
        "is_crypto": is_crypto,
        "as_of_utc": datetime.now(timezone.utc).isoformat(),
        "fmp_fetched_at": fmp_bundle.get("_fetched_at"),
        "realtime": {
            "spot_px": round(live_spot, 4) if live_spot is not None else None,
            "quote_source": live_quote_source,
            "quote_ts": live_quote_ts,
            "market_cap_usd": rt_mcap,
            "enterprise_value_usd": rt_ev,
            "float_market_cap_usd": float_mcap_usd,
            "locked_overhang_usd": locked_overhang_usd,
            "day_change_pct": _safe_float(prof.get("changePercentage")),
            "volume": vol_today,
            "avg_volume": vol_avg,
            "rel_volume": rel_vol,
            "adv_usd_20d": _safe_float(comp.get("adv_usd_20d")),
            "float_turnover_pct": float_turnover_pct,
        },
        "float_and_unlocks": {
            "free_float_pct": free_float_pct,
            "locked_pct": locked_pct,
            "float_shares": float_shares,
            "outstanding_shares": shares_out,
            "locked_shares": locked_shares,
            "float_source_url": sf_fmp.get("source"),
            "float_as_of": sf_fmp.get("date"),
            "held_pct_insiders": _pct_from_ratio(y_short.get("held_pct_insiders"), 2),
            "held_pct_institutions": _pct_from_ratio(y_short.get("held_pct_institutions"), 2),
            "shares_short": shares_short,
            "shares_short_prior": _safe_float(y_short.get("shares_short_prior_month")),
            "short_pct_float": short_pct_true_float,
            "days_to_cover": _safe_float(y_short.get("short_ratio_days_to_cover")),
            "dilution_yoy_pct": dilution_yoy_pct,
            "sbc_pct_revenue": _pct_from_ratio(km.get("stockBasedCompensationToRevenueTTM"), 2),
            "lockup": lockup_info,
            "share_history": share_history[-8:],
            "insider_90d": dict(ins_agg) if ins_agg else {"buy_cnt": 0, "buy_usd": 0.0, "sell_cnt": 0, "sell_usd": 0.0},
            "supply_filings": [
                {
                    "form_type": r["form_type"],
                    "filing_date": str(r["filing_date"]),
                    "source_url": r["source_url"],
                }
                for r in supply_filings
            ],
        },
        "valuation": {
            "trailing_pe": _safe_float(ratios.get("priceToEarningsRatioTTM")) or _safe_float(y_fund.get("trailing_pe")),
            "forward_pe": _safe_float(y_fund.get("forward_pe")),
            "peg_ratio": _safe_float(ratios.get("priceToEarningsGrowthRatioTTM")) or _safe_float(y_fund.get("peg_ratio")),
            "ev_to_sales": _safe_float(km.get("evToSalesTTM")),
            "ev_to_ebitda": _safe_float(km.get("evToEBITDATTM")) or _safe_float(y_fund.get("ev_to_ebitda")),
            "ev_to_ocf": _safe_float(km.get("evToOperatingCashFlowTTM")),
            "ev_to_fcf": _safe_float(km.get("evToFreeCashFlowTTM")),
            "price_to_sales": _safe_float(ratios.get("priceToSalesRatioTTM")) or _safe_float(y_fund.get("price_to_sales")),
            "price_to_book": _safe_float(ratios.get("priceToBookRatioTTM")),
            "earnings_yield_pct": _pct_from_ratio(km.get("earningsYieldTTM"), 2),
            "fcf_yield_pct": _pct_from_ratio(km.get("freeCashFlowYieldTTM"), 2),
            "dividend_yield_pct": _pct_from_ratio(ratios.get("dividendYieldTTM"), 2),
        },
        "profitability": {
            "revenue_growth_pct": _pct_from_ratio(y_fund.get("revenue_growth"), 1),
            "gross_margin_pct": _pct_from_ratio(ratios.get("grossProfitMarginTTM") if ratios.get("grossProfitMarginTTM") is not None else y_fund.get("gross_margins"), 1),
            "ebitda_margin_pct": _pct_from_ratio(ratios.get("ebitdaMarginTTM"), 1),
            "ebit_margin_pct": _pct_from_ratio(ratios.get("ebitMarginTTM"), 1),
            "operating_margin_pct": _pct_from_ratio(ratios.get("operatingProfitMarginTTM") if ratios.get("operatingProfitMarginTTM") is not None else y_fund.get("operating_margins"), 1),
            "net_margin_pct": _pct_from_ratio(ratios.get("netProfitMarginTTM") if ratios.get("netProfitMarginTTM") is not None else y_fund.get("profit_margins"), 1),
            "roe_pct": _pct_from_ratio(km.get("returnOnEquityTTM"), 1),
            "roa_pct": _pct_from_ratio(km.get("returnOnAssetsTTM"), 1),
            "roic_pct": _pct_from_ratio(km.get("returnOnInvestedCapitalTTM"), 1),
            "roce_pct": _pct_from_ratio(km.get("returnOnCapitalEmployedTTM"), 1),
            "rd_pct_revenue": _pct_from_ratio(km.get("researchAndDevelopementToRevenueTTM"), 1),
            "sga_pct_revenue": _pct_from_ratio(km.get("salesGeneralAndAdministrativeToRevenueTTM"), 1),
            "sbc_pct_revenue": _pct_from_ratio(km.get("stockBasedCompensationToRevenueTTM"), 1),
            "income_quality": _safe_float(km.get("incomeQualityTTM")),
        },
        "balance_sheet": {
            "cash_usd": cash_usd,
            "total_debt_usd": debt_usd,
            "net_cash_usd": net_cash_usd,
            "shareholders_equity_usd": _safe_float(latest_fin.get("shareholders_equity_usd")),
            "working_capital_usd": _safe_float(km.get("workingCapitalTTM")),
            "net_debt_to_ebitda": _safe_float(km.get("netDebtToEBITDATTM")),
            "current_ratio": _safe_float(ratios.get("currentRatioTTM")) or _safe_float(km.get("currentRatioTTM")),
            "quick_ratio": _safe_float(ratios.get("quickRatioTTM")),
            "debt_to_equity": _safe_float(ratios.get("debtToEquityRatioTTM")),
            "interest_coverage": _safe_float(ratios.get("interestCoverageRatioTTM")),
            "capex_pct_revenue": _pct_from_ratio(km.get("capexToRevenueTTM"), 1),
            "cash_conversion_days": _safe_float(km.get("cashConversionCycleTTM")),
            "runway_months": _safe_float(ed_pl.get("runway_months")),
            "latest_period_end": str(latest_fin["period_end"]) if latest_fin.get("period_end") else None,
        },
        "microstructure_and_profile": {
            "beta": _safe_float(prof.get("beta")) or _safe_float(y_fund.get("beta")),
            "range_52w": prof.get("range"),
            "exchange": prof.get("exchange"),
            "ceo": prof.get("ceo"),
            "employees": int(float(prof["fullTimeEmployees"])) if prof.get("fullTimeEmployees") else None,
            "country": prof.get("country"),
            "cik": prof.get("cik") or comp.get("cik"),
            "isin": prof.get("isin"),
            "cusip": prof.get("cusip"),
            "next_earnings_date": y_fund.get("next_earnings_date"),
            "analyst_count": y_fund.get("analyst_count"),
            "target_mean_price": _safe_float(y_fund.get("target_mean_price")),
            "target_low_price": _safe_float(y_fund.get("target_low_price")),
            "target_high_price": _safe_float(y_fund.get("target_high_price")),
            "finra_short_vol_pct": _safe_float(finra["short_vol_ratio_pct"]) if finra else None,
            "finra_short_vol_20d_avg": _safe_float(finra["ratio_20d_avg"]) if finra else None,
            "finra_short_vol_zscore": _safe_float(finra["ratio_zscore"]) if finra else None,
            "iv30_pct": _pct_from_ratio(opt_surf["iv30"], 1) if opt_surf else None,
            "iv60_pct": _pct_from_ratio(opt_surf["iv60"], 1) if opt_surf else None,
            "iv_rank_52w": _safe_float(opt_surf["iv_rank_252d"]) if opt_surf else None,
            "put_call_vol_ratio": _safe_float(opt_surf["put_call_vol_ratio"]) if opt_surf else None,
            "total_call_oi": int(opt_surf["total_call_oi"]) if (opt_surf and opt_surf.get("total_call_oi") is not None) else None,
            "total_put_oi": int(opt_surf["total_put_oi"]) if (opt_surf and opt_surf.get("total_put_oi") is not None) else None,
        },
    }
