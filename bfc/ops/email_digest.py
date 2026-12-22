"""Personalized Session-Aware Email Digest Builder & Resend Sender.

Supports three purpose-built executive briefings (all in US Eastern Time with full company names):
  1. Pre-Market Briefing (~9:00 AM ET Mon-Fri):
     - Live US Equity Futures (ES, NQ, RTY, YM, VIX, 10Y, WTI, Gold, DXY) & Implied Open Bias
     - Top Morning Macro & Covered-Equity News Headlines + Alpaca SIP Pre-Market Gap Movers
     - My Book Live Snapshot, Portfolio Health & Today's Catalyst / Sell Alerts
     - Top Options R:R & Vol Edge Setups + Fresh SEC Filings + Top Signals & Smart Money
  2. Post-Close Recap (~4:30 PM ET Mon-Fri):
     - Closing Cross-Asset Tape, Breadth & Sector Leadership
     - My Book P&L, Today's Auto-Executed / Closed Trades & Top Winners / Laggards
     - Automated Model Portfolios Race (incl. Volatility Regime Alpha)
     - Options R:R Edge + Fresh SEC Filings + Upcoming Catalysts + Top Signals
  3. Weekly Executive Review (Sunday 6:00 PM ET):
     - 5-Day Cross-Asset Tape, 9-Model Leaderboard, Active Regime Meta-Weights & Desk Hit Rates
     - Full Week Executed Trades Recap, Portfolio Health & Week-Ahead Binary Catalysts
"""

from __future__ import annotations

import html
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from bfc.config import Settings, load_settings
from bfc.db import Database
from bfc.ops.scanner import scan_elite_13f_flows, scan_insider_transactions

log = logging.getLogger("bfc.ops.email_digest")
ET_TZ = ZoneInfo("America/New_York")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _fmt_usd(v: float | int | None) -> str:
    if v is None:
        return "-"
    f = float(v)
    a = abs(f)
    sign = "-$" if f < 0 else "$"
    if a >= 1e9:
        return f"{sign}{a/1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}{a/1e6:.1f}M"
    if a >= 1e3:
        return f"{sign}{a/1e3:.1f}K"
    return f"{sign}{a:,.0f}"


def _fmt_signed_usd(v: float | int | None) -> str:
    if v is None:
        return "-"
    f = float(v)
    return f"+${f:,.0f}" if f >= 0 else f"-${abs(f):,.0f}"


def _fmt_pct(v: float | None, digits: int = 2) -> str:
    if v is None:
        return "-"
    f = float(v)
    return f"{'+' if f >= 0 else ''}{f:.{digits}f}%"


def _pct_color(v: float | None, invert: bool = False) -> str:
    if v is None:
        return "#8ea4b8"
    f = float(v)
    if invert:
        f = -f
    return "#34d399" if f >= 0 else "#f87171"


def _classify_session_kind(session_label: str) -> str:
    s = (session_label or "").lower()
    if "week" in s or "sunday" in s:
        return "weekly"
    if "pre" in s or "morning" in s or "open" in s:
        return "premarket"
    return "postclose"


def _section_head(title: str, subtitle: str = "") -> str:
    sub_html = f"<span style='font-weight:400;color:#8ea4b8;font-size:11px;text-transform:none;letter-spacing:0;margin-left:8px;'>{_e(subtitle)}</span>" if subtitle else ""
    return (
        f"<h3 style='color:#d4a448;font-size:12.5px;text-transform:uppercase;letter-spacing:0.07em;"
        f"margin:18px 0 8px 0;padding-bottom:4px;border-bottom:1px solid #1e364d;'>"
        f"{_e(title)}{sub_html}</h3>"
    )


def build_user_digest(
    admin_db: Database,
    handle: str,
    session_label: str = "Daily Briefing",
    *,
    settings: Settings | None = None,
    app_db: Database | None = None,
) -> dict[str, Any]:
    """Assembles a rich, session-aware HTML email briefing for `handle`."""
    cfg = settings or load_settings()
    base_url = (os.environ.get("BFC_PUBLIC_BASE_URL") or cfg.public_base_url or "https://bfcap.ai").rstrip("/")
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ET_TZ)
    now_et_str = now_et.strftime("%a %b %d, %Y · %I:%M %p ET")
    skind = _classify_session_kind(session_label)

    own_app_db = False
    if app_db is None:
        try:
            app_db = Database.from_settings(cfg, use_app_role=True)
            own_app_db = True
        except Exception:
            app_db = None

    try:
        with admin_db.connection() as conn:
            user = conn.execute(
                """
                SELECT u.id, u.handle, u.display_name, u.email,
                       up.universe_packs, up.include_sectors, up.exclude_sectors
                FROM users u
                JOIN user_profiles up ON up.user_id = u.id
                WHERE u.handle = %s AND u.is_active
                """,
                (handle,),
            ).fetchone()
            if not user:
                raise ValueError(f"User '{handle}' not found")
            uid = user["id"]

            # Top balanced consensus signals (4 bullish + 4 bearish) with full company names
            bull_cons = conn.execute(
                """
                SELECT s.ticker, c.name, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                       s.consensus_score::float8 AS consensus_score, s.qualifies_for_structuring,
                       b.close::float8 AS spot_px
                FROM v_user_consensus_signals s
                JOIN companies c ON c.id = s.company_id
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = s.company_id ORDER BY ts DESC LIMIT 1) b ON true
                WHERE s.user_id = %s AND s.consensus_score > 0
                ORDER BY s.qualifies_for_structuring DESC, s.consensus_score DESC
                LIMIT 4
                """,
                (uid,),
            ).fetchall()
            bear_cons = conn.execute(
                """
                SELECT s.ticker, c.name, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                       s.consensus_score::float8 AS consensus_score, s.qualifies_for_structuring,
                       b.close::float8 AS spot_px
                FROM v_user_consensus_signals s
                JOIN companies c ON c.id = s.company_id
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = s.company_id ORDER BY ts DESC LIMIT 1) b ON true
                WHERE s.user_id = %s AND s.consensus_score < 0
                ORDER BY s.qualifies_for_structuring DESC, s.consensus_score ASC
                LIMIT 4
                """,
                (uid,),
            ).fetchall()
            consensus = list(bull_cons) + list(bear_cons)

            # Upcoming binary catalysts (14 days, with company names)
            cat_days = 10 if skind == "weekly" else 14
            catalysts = conn.execute(
                """
                SELECT DISTINCT ON (c.ticker, ev.event_type)
                       c.ticker, c.name, c.sector, ev.event_type, ev.title, ev.event_date, ev.is_binary
                FROM corporate_events ev
                JOIN companies c ON c.id = ev.company_id
                JOIN universe_pack_members pm ON pm.company_id = c.id
                WHERE pm.pack_code = ANY(%s)
                  AND ev.event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + %s * INTERVAL '1 day')
                  AND ev.is_binary = true
                ORDER BY c.ticker, ev.event_type, ev.event_date ASC
                LIMIT 12
                """,
                (list(user["universe_packs"] or ["sp500"]), cat_days),
            ).fetchall()

            # Fresh SEC filings (last 24h for daily, 7d for weekly)
            sec_hours = 168 if skind == "weekly" else 36
            recent_sec = conn.execute(
                """
                SELECT c.ticker, c.name AS company_name, sf.form_type, sf.filing_date,
                       sf.source_url, e8.event_category, e8.severity_flag, e8.headline
                FROM sec_filings sf
                JOIN companies c ON c.id = sf.company_id
                LEFT JOIN sec_8k_events e8
                       ON e8.company_id = sf.company_id AND e8.accession_number = sf.accession_number
                WHERE sf.created_at >= now() - (%s * INTERVAL '1 hour')
                  AND sf.form_type IN ('8-K', '10-K', '10-Q', '20-F', 'S-3', '13D', '13G')
                ORDER BY (e8.severity_flag = 'high') DESC, sf.filing_date DESC, sf.created_at DESC
                LIMIT 10
                """,
                (sec_hours,),
            ).fetchall()

            # Watchlist tickers for tagging
            wl_rows = conn.execute(
                """
                SELECT DISTINCT c.ticker
                FROM user_watchlist_items wi
                JOIN user_watchlists w ON w.id = wi.watchlist_id
                JOIN companies c ON c.id = wi.company_id
                WHERE w.user_id = %s
                """,
                (uid,),
            ).fetchall()
            wl_tickers = {str(r["ticker"]).upper() for r in wl_rows}

            # Live benchmark tape (SPY, QQQ, IWM, DIA, TLT, GLD)
            tape_rows = conn.execute(
                """
                SELECT c.ticker, c.name,
                       b0.close::float8 AS close,
                       CASE WHEN b1.close > 0 THEN ROUND(((b0.close / b1.close) - 1.0) * 100.0, 2)::float8 END AS ret_1d,
                       CASE WHEN b5.close > 0 THEN ROUND(((b0.close / b5.close) - 1.0) * 100.0, 2)::float8 END AS ret_5d
                FROM companies c
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1) b0 ON true
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 1 LIMIT 1) b1 ON true
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 5 LIMIT 1) b5 ON true
                WHERE c.ticker = ANY(%s) AND b0.close IS NOT NULL
                """,
                (["SPY", "QQQ", "IWM", "DIA", "TLT", "GLD"],),
            ).fetchall()
            t_ord = {"SPY": 0, "QQQ": 1, "IWM": 2, "DIA": 3, "TLT": 4, "GLD": 5}
            tape = sorted([dict(r) for r in tape_rows], key=lambda x: t_ord.get(x["ticker"], 9))

            # Breadth across active equities
            br_row = conn.execute(
                """
                WITH latest AS (
                    SELECT c.id,
                           b0.close::float8 AS c0,
                           b1.close::float8 AS c1
                    FROM companies c
                    LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1) b0 ON true
                    LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 1 LIMIT 1) b1 ON true
                    WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
                )
                SELECT COUNT(*) FILTER (WHERE c0 IS NOT NULL AND c1 IS NOT NULL AND c0 > c1)::int AS adv,
                       COUNT(*) FILTER (WHERE c0 IS NOT NULL AND c1 IS NOT NULL AND c0 < c1)::int AS dec,
                       COUNT(*) FILTER (WHERE c0 IS NOT NULL AND c1 IS NOT NULL)::int AS tot
                FROM latest
                """
            ).fetchone()

        # Live Alpaca Paper NAV & Day P&L
        alp_equity: float | None = None
        alp_day_pnl: float | None = None
        alp_day_pct: float | None = None
        try:
            from bfc.ops.alpaca import AlpacaAccountRouter

            bridge = AlpacaAccountRouter.for_user(cfg, admin_db, user_handle=handle).bridge_for_manual()
            if bridge and bridge.is_configured:
                asum = bridge.get_account_summary()
                if asum.get("equity_usd"):
                    alp_equity = float(asum["equity_usd"])
                if asum.get("day_pnl_usd") is not None:
                    alp_day_pnl = float(asum["day_pnl_usd"])
                if asum.get("day_pnl_pct") is not None:
                    alp_day_pct = float(asum["day_pnl_pct"])
        except Exception:
            pass

        # Live Trade Tracker + Portfolio Co-Pilot
        tracker: dict[str, Any] = {}
        advisor: dict[str, Any] = {}
        held_tickers: set[str] = set()
        if app_db is not None:
            try:
                from bfc.ops.auto_executor import fetch_trade_tracker
                from bfc.ops.portfolio_advisor import build_portfolio_advisor

                tracker = fetch_trade_tracker(admin_db, app_db, user_id=uid, user_handle=handle, nav_override_usd=alp_equity)
                advisor = build_portfolio_advisor(admin_db, app_db, user_id=uid, nav_override_usd=alp_equity)
                held_tickers = {
                    str(t["ticker"]).upper()
                    for t in (tracker.get("trades") or [])
                    if t.get("status") == "open"
                }
            except Exception as exc:  # noqa: BLE001
                log.warning("Digest tracker/advisor skipped for %s: %s", handle, exc)

        # Pre-Market Futures, Headlines & Movers (for Pre-Market session)
        premarket: dict[str, Any] | None = None
        if skind == "premarket":
            try:
                from bfc.ops.premarket_pulse import get_premarket_pulse

                premarket = get_premarket_pulse(admin_db, cfg, force=False)
            except Exception as exc:  # noqa: BLE001
                log.warning("Digest premarket pulse skipped: %s", exc)

        # Model Portfolios Leaderboard (Post-Close & Weekly)
        model_rows: list[dict[str, Any]] = []
        if skind in ("postclose", "weekly"):
            try:
                from bfc.ops.model_portfolios import fetch_model_portfolios_overview

                mp_ov = fetch_model_portfolios_overview(admin_db)
                for p in (mp_ov.get("portfolios") or []):
                    if not p.get("is_active", True):
                        continue
                    pm = p.get("metrics") or {}
                    model_rows.append({
                        "name": p.get("name"),
                        "style_badge": p.get("style_badge"),
                        "open_positions": pm.get("open_positions", 0),
                        "nav_usd": pm.get("nav_usd", 100000.0),
                        "return_pct": pm.get("total_return_pct", 0.0),
                        "alpha_vs_spy_pct": pm.get("alpha_vs_spy_pct"),
                        "win_rate_pct": pm.get("win_rate_pct"),
                    })
                model_rows.sort(key=lambda x: -(float(x.get("return_pct") or 0.0)))
            except Exception:
                model_rows = []

        # Weekly Desk Calibration & Regime Meta-Weights (Weekly only)
        regime_meta: dict[str, Any] | None = None
        if skind == "weekly":
            try:
                from bfc.ops.meta_weighter import get_active_regime_weights

                regime_meta = get_active_regime_weights(admin_db)
            except Exception:
                regime_meta = None

        # Top 4 Options R:R & Vol Edge Setups
        opt_picks: list[dict[str, Any]] = []
        try:
            from bfc.ops.options_scanner import scan_options_opportunities

            seen_o: set[str] = set()
            for strat, lbl, vf, mrr in (
                ("call_spread", "Bull Call Spread", "smart", 1.5),
                ("put_spread", "Bear Put Spread", "smart", 1.5),
                ("iron_condor", "Iron Condor (Rich Vol)", "rich", 0.30),
            ):
                sc = scan_options_opportunities(
                    admin_db,
                    strategy=strat,
                    user_handle=handle,
                    min_rr=mrr,
                    direction="aligned" if strat != "iron_condor" else "any",
                    vol_filter=vf,
                    avoid_catalyst=True,
                    limit=5,
                )
                for op in (sc.get("opportunities") or []):
                    tk = str(op.get("ticker") or "").upper()
                    if not tk or tk in seen_o:
                        continue
                    seen_o.add(tk)
                    opt_picks.append({
                        "ticker": tk,
                        "name": op.get("name") or tk,
                        "structure": op.get("structure") or lbl,
                        "rr": op.get("rr"),
                        "dte": op.get("dte"),
                        "iv30_pct": op.get("iv30_pct"),
                        "vrp_pts": op.get("vrp_pts"),
                        "why": op.get("why") or "",
                    })
                    break
        except Exception:
            opt_picks = []

        # Smart Money (Form 4 + Elite 13F) with company name lookup
        is_biotech_focus = "healthcare_biotech_200" in (user["universe_packs"] or [])
        ins_sector = "Healthcare" if (is_biotech_focus and "sp500" not in (user["universe_packs"] or [])) else None
        ins_data = scan_insider_transactions(admin_db, tx_code="P", discretionary_only=True, sector=ins_sector, limit=4)
        f13_style = "biotech_specialist" if is_biotech_focus and ("nasdaq100" not in (user["universe_packs"] or [])) else None
        f13_data = scan_elite_13f_flows(admin_db, fund_style=f13_style, action="INCREASED", limit=4)

        sm_tkrs = list({
            str(x.get("ticker")).upper()
            for x in ((ins_data.get("buy_clusters") or []) + (f13_data.get("conviction_clusters") or []))
            if x.get("ticker")
        })
        name_map: dict[str, str] = {}
        if sm_tkrs:
            with admin_db.connection() as conn:
                for nr in conn.execute("SELECT ticker, name FROM companies WHERE ticker = ANY(%s)", (sm_tkrs,)).fetchall():
                    name_map[str(nr["ticker"]).upper()] = nr["name"] or nr["ticker"]

        # ---------- BUILD SESSION-SPECIFIC HERO BLOCK ----------
        session_block_html = ""
        subject_pulse = ""

        if skind == "premarket" and premarket:
            pm_nar = premarket.get("narrative") or {}
            futs = premarket.get("futures") or []
            es_f = next((f for f in futs if f.get("code") == "ES"), None)
            if es_f and es_f.get("chg_pct") is not None:
                subject_pulse = f"ES {_fmt_pct(es_f['chg_pct'], 2)}"
            fut_cells = ""
            for f in futs[:6]:
                c_col = _pct_color(f.get("chg_pct"), invert=(f.get("code") == "VIX"))
                px_s = f"{float(f['price']):.2f}%" if (f.get("code") == "10Y" and f.get("price") is not None) else (f"{float(f['price']):,.2f}" if f.get("price") is not None else "-")
                fut_cells += (
                    f"<td style='padding:8px 6px;background:#0f1d2b;border:1px solid #1e364d;text-align:center;'>"
                    f"<div style='font-size:10px;color:#8ea4b8;font-weight:700;'>{_e(f.get('code'))}</div>"
                    f"<div style='font-size:12px;color:#fff;font-weight:700;margin:2px 0;'>{px_s}</div>"
                    f"<div style='font-size:11px;color:{c_col};font-weight:700;'>{_fmt_pct(f.get('chg_pct'))}</div>"
                    f"</td>"
                )
            hl_li = "".join(
                f"<li style='margin-bottom:5px;color:#d6e3f0;line-height:1.38;'>"
                f"<a href='{_e(h.get('url') or base_url)}' style='color:#e5edf5;text-decoration:none;font-weight:600;'>{_e(h.get('title'))}</a> "
                f"<span style='color:#8ea4b8;font-size:11px;'>({_e(h.get('site'))}{' · ' + _e(h.get('symbol')) if h.get('symbol') else ''})</span>"
                f"</li>"
                for h in (premarket.get("headlines") or [])[:5]
            )
            mv = premarket.get("movers") or {}
            g_str = ", ".join(f"<strong style='color:#34d399;'>{_e(m['ticker'])}</strong> ({_e(m['name'][:18])}) {_fmt_pct(m['chg_pct'],1)}" for m in (mv.get("gainers") or [])[:3])
            l_str = ", ".join(f"<strong style='color:#f87171;'>{_e(m['ticker'])}</strong> ({_e(m['name'][:18])}) {_fmt_pct(m['chg_pct'],1)}" for m in (mv.get("losers") or [])[:3])

            session_block_html = (
                _section_head("Into the Open · Live Futures & Pre-Market Pulse", pm_nar.get("bias_label") or "")
                + f"<div style='padding:9px 12px;background:#0f2233;border-left:3px solid #38bdf8;border-radius:5px;font-size:12.5px;color:#e5edf5;margin-bottom:10px;'>"
                + f"<strong style='color:#38bdf8;'>{_e(pm_nar.get('bias_label','INTO THE OPEN'))}:</strong> {_e(pm_nar.get('summary',''))}</div>"
                + f"<table style='width:100%;border-collapse:separate;border-spacing:4px 0;margin-bottom:10px;'><tr>{fut_cells}</tr></table>"
                + (f"<div style='font-size:12px;color:#d6e3f0;margin-bottom:8px;'><strong>Pre-Market Movers:</strong> {g_str or 'Flat'} &nbsp;|&nbsp; {l_str or 'Flat'}</div>" if (g_str or l_str) else "")
                + (f"<div style='font-size:11px;color:#d4a448;font-weight:700;text-transform:uppercase;margin:8px 0 4px 0;'>Main Morning Stories</div><ul style='margin:0;padding-left:18px;font-size:12px;'>{hl_li}</ul>" if hl_li else "")
            )
        else:
            # Post-Close or Weekly Tape + Breadth
            ret_key = "ret_5d" if skind == "weekly" else "ret_1d"
            ret_lbl = "5D" if skind == "weekly" else "1D"
            spy_row = next((t for t in tape if t["ticker"] == "SPY"), None)
            if spy_row and spy_row.get(ret_key) is not None:
                subject_pulse = f"SPY {_fmt_pct(spy_row[ret_key], 2)} ({ret_lbl})"
            tape_cells = ""
            for t in tape:
                rv = t.get(ret_key)
                tape_cells += (
                    f"<td style='padding:8px 6px;background:#0f1d2b;border:1px solid #1e364d;text-align:center;'>"
                    f"<div style='font-size:10px;color:#8ea4b8;font-weight:700;'>{_e(t['ticker'])}</div>"
                    f"<div style='font-size:12px;color:#fff;font-weight:700;margin:2px 0;'>${float(t['close']):,.2f}</div>"
                    f"<div style='font-size:11px;color:{_pct_color(rv)};font-weight:700;'>{_fmt_pct(rv)}</div>"
                    f"</td>"
                )
            br_line = ""
            if br_row and br_row["tot"]:
                adv_p = round(100.0 * br_row["adv"] / br_row["tot"])
                br_line = f"Market Breadth: <strong style='color:#34d399;'>{br_row['adv']} Advancing ({adv_p}%)</strong> · <strong style='color:#f87171;'>{br_row['dec']} Declining</strong> across {br_row['tot']} covered equities."
            session_block_html = (
                _section_head(f"{'Weekly (5D)' if skind == 'weekly' else 'Closing'} Market Tape & Breadth", f"{ret_lbl} performance")
                + f"<table style='width:100%;border-collapse:separate;border-spacing:4px 0;margin-bottom:8px;'><tr>{tape_cells}</tr></table>"
                + (f"<div style='font-size:12px;color:#cbd5e1;margin-bottom:6px;'>{br_line}</div>" if br_line else "")
            )

        # Macro Strategist Top-Down Summary + Upcoming Macro Releases
        macro_block_html = ""
        try:
            from bfc.ops.macro_strategist import fetch_latest_macro_strategist_brief

            with db.connection() as mconn:
                mb = fetch_latest_macro_strategist_brief(mconn)
                m_ev = mconn.execute(
                    """
                    SELECT event_date, title, is_binary
                    FROM corporate_events
                    WHERE event_type = 'macro'
                      AND event_date >= CURRENT_DATE
                      AND event_date <= CURRENT_DATE + INTERVAL '10 days'
                    ORDER BY event_date ASC, is_binary DESC
                    LIMIT 4
                    """
                ).fetchall()
            mtel = mb.get("telemetry") or {}
            mrt = mtel.get("rates") or {}
            mdl = mtel.get("dollar") or {}
            mec = mtel.get("econ_reports") or {}
            mcv = mtel.get("credit_vol") or {}
            kpi_line = " · ".join(
                bit for bit in [
                    f"10Y {mrt['dgs10_pct']:.2f}%" if mrt.get("dgs10_pct") is not None else "",
                    f"Real {mrt['real_10y_tips_pct']:.2f}%" if mrt.get("real_10y_tips_pct") is not None else "",
                    f"USD {mdl['chg_60d_pct']:+.1f}%/60D" if mdl.get("chg_60d_pct") is not None else "",
                    f"CPI {mec['cpi_yoy_pct']:.1f}%" if mec.get("cpi_yoy_pct") is not None else "",
                    f"Claims {int(mec['icsa_4w_avg']//1000)}K" if mec.get("icsa_4w_avg") else "",
                    f"HY {mcv['hy_oas_pct']:.2f}%" if mcv.get("hy_oas_pct") is not None else "",
                ] if bit
            )
            ev_line = " · ".join(f"<strong>{str(r['event_date'])[5:]}</strong> {_e(str(r['title']).replace('US Macro: ', '')[:42])}" for r in m_ev)
            macro_block_html = (
                _section_head("Top-Down Macro Strategist", str(mb.get("macro_stance") or "").replace("_", " ").upper())
                + f"<div style='padding:8px 11px;background:#0f1d2b;border:1px solid #1e364d;border-left:3px solid #d4a448;border-radius:6px;font-size:12px;color:#d6e3f0;'>"
                + f"<div style='color:#fff;font-weight:700;margin-bottom:3px;'>{_e(mb.get('headline') or '')}</div>"
                + f"<div style='color:#8ea4b8;font-size:11px;margin-bottom:4px;'>{kpi_line}</div>"
                + f"<div>{_e(mb.get('executive_summary') or '')}</div>"
                + (f"<div style='margin-top:6px;padding-top:5px;border-top:1px solid #1e364d;font-size:11px;color:#f5c249;'>Next US Macro Releases: {ev_line}</div>" if ev_line else "")
                + "</div>"
            )
        except Exception:  # noqa: BLE001
            macro_block_html = ""

        # ---------- SECTION 2: MY BOOK LIVE SNAPSHOT & AUTONOMOUS EXECUTION ----------
        tsum = tracker.get("summary") or {}
        am = advisor.get("metrics") or {}
        all_trades = tracker.get("trades") or []
        open_trades = [t for t in all_trades if t.get("status") == "open"]

        cutoff_dt = now_utc - timedelta(days=7 if skind == "weekly" else 1)
        recent_activity: list[dict[str, Any]] = []
        for t in all_trades:
            ex_s = t.get("executed_at") or ""
            cl_s = t.get("closed_at") or ""
            is_recent = False
            for ts_s in (ex_s, cl_s):
                if ts_s:
                    try:
                        if datetime.fromisoformat(str(ts_s).replace("Z", "+00:00")) >= cutoff_dt:
                            is_recent = True
                    except Exception:
                        pass
            if is_recent:
                recent_activity.append(t)

        nav_disp = _fmt_usd(alp_equity or tsum.get("nav_usd") or 100000)
        day_pnl_disp = (
            f"{_fmt_signed_usd(alp_day_pnl)} ({_fmt_pct(alp_day_pct)})"
            if alp_day_pnl is not None
            else f"{_fmt_signed_usd(tsum.get('total_pnl_usd'))} ({float(tsum.get('total_r') or 0):+.2f}R)"
        )
        day_pnl_col = _pct_color(alp_day_pnl if alp_day_pnl is not None else tsum.get("total_pnl_usd"))
        h_grade = am.get("health_grade") or "-"
        h_score = am.get("health_score")
        h_col = "#34d399" if (h_score or 0) >= 80 else ("#f5c249" if (h_score or 0) >= 62 else "#f87171")

        book_kpis = (
            "<table style='width:100%;border-collapse:separate;border-spacing:5px 0;margin-bottom:10px;'><tr>"
            f"<td style='padding:8px;background:#0f1d2b;border:1px solid #1e364d;width:25%;'>"
            f"<div style='font-size:10px;color:#8ea4b8;text-transform:uppercase;'>Alpaca Paper NAV</div>"
            f"<div style='font-size:15px;color:#fff;font-weight:800;margin-top:2px;'>{nav_disp}</div>"
            f"<div style='font-size:11px;color:{day_pnl_col};font-weight:700;'>{day_pnl_disp}</div></td>"
            f"<td style='padding:8px;background:#0f1d2b;border:1px solid #1e364d;width:25%;'>"
            f"<div style='font-size:10px;color:#8ea4b8;text-transform:uppercase;'>Portfolio Health</div>"
            f"<div style='font-size:15px;color:{h_col};font-weight:800;margin-top:2px;'>{_e(h_grade)} · {h_score if h_score is not None else '-'}/100</div>"
            f"<div style='font-size:11px;color:#8ea4b8;'>{_e(tsum.get('mandate_label') or 'Capital-Preserving')}</div></td>"
            f"<td style='padding:8px;background:#0f1d2b;border:1px solid #1e364d;width:25%;'>"
            f"<div style='font-size:10px;color:#8ea4b8;text-transform:uppercase;'>Active Slots & Net</div>"
            f"<div style='font-size:15px;color:#fff;font-weight:800;margin-top:2px;'>{tsum.get('open_trades',0)} / {tsum.get('target_positions',15)}</div>"
            f"<div style='font-size:11px;color:#38bdf8;'>Net {_fmt_pct(am.get('net_exposure_pct'), 0)} · {am.get('defined_risk_pct',0)}% def-risk</div></td>"
            f"<td style='padding:8px;background:#0f1d2b;border:1px solid #1e364d;width:25%;'>"
            f"<div style='font-size:10px;color:#8ea4b8;text-transform:uppercase;'>Auto-Exec Mandate</div>"
            f"<div style='font-size:14px;color:{'#34d399' if tsum.get('auto_execute_enabled', True) else '#f5c249'};font-weight:800;margin-top:2px;'>{'ON (Paper)' if tsum.get('auto_execute_enabled', True) else 'PAUSED'}</div>"
            f"<div style='font-size:11px;color:#8ea4b8;'>Win {tsum.get('win_rate_pct') or '-'}% · {float(tsum.get('total_r') or 0):+.2f}R</div></td>"
            "</tr></table>"
        )

        # Recent Executed / Closed Trades table
        act_rows_html = ""
        for t in recent_activity[:6]:
            mode_tag = "AUTO" if t.get("execution_mode") == "auto_mandate" else "BOOKED"
            st_lbl = "CLOSED" if t.get("status") == "closed" else f"LIVE · {mode_tag}"
            st_col = "#34d399" if t.get("status") == "open" else "#f5c249"
            cur_px = t.get("exit_px") if t.get("status") == "closed" else t.get("mark_px")
            px_pair = f"${float(t['entry_px']):.2f} → ${float(cur_px):.2f}" if (t.get("entry_px") and cur_px) else "-"
            act_rows_html += (
                f"<tr>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;'><strong style='color:#fff;'>{_e(t['ticker'])}</strong> <span style='color:#8ea4b8;font-size:11px;'>{_e(str(t.get('name',''))[:24])}</span></td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#d4a448;font-size:11.5px;'>{_e(str(t.get('structure_kind','')).replace('_',' '))}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:{st_col};font-size:11px;font-weight:700;'>{st_lbl}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#cbd5e1;font-size:11.5px;'>{px_pair}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:{_pct_color(t.get('live_pct'))};font-weight:700;'>{_fmt_pct(t.get('live_pct'))} ({float(t.get('live_r') or 0):+.2f}R)</td>"
                f"</tr>"
            )
        recent_trades_html = (
            f"<div style='font-size:11px;color:#d4a448;font-weight:700;text-transform:uppercase;margin:8px 0 4px 0;'>"
            f"{'Trades Executed / Closed This Week' if skind == 'weekly' else 'Recent Executed / Closed Trades (24h)'} ({len(recent_activity)})</div>"
            f"<table style='width:100%;border-collapse:collapse;font-size:12px;background:#0f1d2b;'>"
            f"<thead><tr style='color:#8ea4b8;text-align:left;font-size:10.5px;'><th style='padding:6px 8px;'>Company</th><th style='padding:6px 8px;'>Structure</th><th style='padding:6px 8px;'>Status</th><th style='padding:6px 8px;'>Entry → Mark</th><th style='padding:6px 8px;'>P&amp;L / R</th></tr></thead>"
            f"<tbody>{act_rows_html}</tbody></table>"
        ) if act_rows_html else ""

        # Sell / Trim / Sector Alerts
        sells = advisor.get("recommended_sells") or []
        if sells:
            sell_alerts_html = (
                "<div style='margin-top:8px;padding:8px 10px;background:#261318;border:1px solid #7f1d1d;border-radius:6px;font-size:12px;'>"
                f"<strong style='color:#f87171;'>Action Alerts on Current Holdings ({len(sells)}):</strong><ul style='margin:4px 0 0 0;padding-left:18px;'>"
                + "".join(
                    f"<li style='margin-bottom:3px;color:#fecaca;'><strong>{_e(a['ticker'])}</strong> ({_e(a['name'][:22])}) · <span style='color:#f5c249;'>{_e(a['action'])}</span> — {_e(str(a.get('reason',''))[:115])}</li>"
                    for a in sells[:4]
                )
                + "</ul></div>"
            )
        else:
            sell_alerts_html = (
                f"<div style='margin-top:8px;padding:7px 10px;background:#0f261e;border:1px solid #166534;border-radius:6px;font-size:12px;color:#86efac;'>"
                f"✓ All {len(open_trades)} open holdings pass your stop-loss, thesis alignment, sector cap &amp; Catalyst Guard rules.</div>"
            )

        # Top Winners & Laggards in Your Book
        movers_in_book_html = ""
        if open_trades:
            ranked_ot = sorted(open_trades, key=lambda x: float(x.get("live_pct") or 0.0), reverse=True)
            best_s = " · ".join(f"<strong style='color:#34d399;'>{_e(t['ticker'])}</strong> {_fmt_pct(t.get('live_pct'),1)}" for t in ranked_ot[:3])
            worst_s = " · ".join(f"<strong style='color:#f87171;'>{_e(t['ticker'])}</strong> {_fmt_pct(t.get('live_pct'),1)}" for t in ranked_ot[-3:][::-1])
            movers_in_book_html = (
                f"<div style='margin-top:7px;font-size:11.5px;color:#cbd5e1;'>"
                f"<strong>Book Leaders:</strong> {best_s} &nbsp;|&nbsp; <strong>Laggards:</strong> {worst_s}</div>"
            )

        # Thesis Drift & Premise Revocation Alerts on Open Holdings
        drift_items: list[tuple[str, str, str, str]] = []
        for t in open_trades:
            dr = t.get("entry_drift") or {}
            st_code = str(dr.get("status") or "UNCHANGED")
            if st_code in ("PREMISE_REVOKED", "REGRESSED", "NEW_RISK", "INCOMPLETE"):
                drift_items.append(
                    (
                        str(t.get("ticker") or ""),
                        str(t.get("name") or "")[:22],
                        st_code,
                        str(dr.get("headline") or ""),
                    )
                )
        drift_alerts_html = ""
        if drift_items:
            drift_alerts_html = (
                "<div style='margin-top:8px;padding:8px 10px;background:#231b0e;border:1px solid #92400e;border-radius:6px;font-size:12px;'>"
                f"<strong style='color:#f5c249;'>Thesis Drift &amp; Premise Revocation Watch ({len(drift_items)}):</strong><ul style='margin:4px 0 0 0;padding-left:18px;'>"
                + "".join(
                    f"<li style='margin-bottom:3px;color:#fde68a;'><strong>{_e(tkr)}</strong> ({_e(nm)}) · "
                    f"<span style='color:{'#f87171' if st in ('PREMISE_REVOKED','REGRESSED') else '#f5c249'};font-weight:700;'>{_e(st.replace('_',' '))}</span>"
                    f" — {_e(hl[:115])}</li>"
                    for tkr, nm, st, hl in drift_items[:5]
                )
                + "</ul></div>"
            )

        my_book_html = (
            _section_head("My Book & Autonomous Mandate", f"{tsum.get('mandate_label') or 'Capital-Preserving Alpha'}")
            + book_kpis
            + sell_alerts_html
            + drift_alerts_html
            + movers_in_book_html
            + recent_trades_html
        )

        # ---------- SECTION 3: MODEL PORTFOLIOS RACE (POST-CLOSE / WEEKLY) ----------
        models_html = ""
        if model_rows:
            m_tr = "".join(
                f"<tr>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#fff;font-weight:600;'>{_e(m['name'])}<div style='font-size:10px;color:#8ea4b8;font-weight:400;'>{_e(m.get('style_badge') or '')}</div></td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#cbd5e1;'>{m['open_positions']}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#fff;'>${float(m['nav_usd']):,.0f}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:{_pct_color(m['return_pct'])};font-weight:700;'>{_fmt_pct(m['return_pct'])}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:{_pct_color(m['alpha_vs_spy_pct'])};'>{_fmt_pct(m['alpha_vs_spy_pct'])}</td>"
                f"</tr>"
                for m in model_rows[:6]
            )
            models_html = (
                _section_head("Automated Model Portfolios Race", "Live $100K simulated books")
                + f"<table style='width:100%;border-collapse:collapse;font-size:12px;background:#0f1d2b;'>"
                + "<thead><tr style='color:#8ea4b8;text-align:left;font-size:10.5px;'><th style='padding:6px 8px;'>Model Portfolio</th><th style='padding:6px 8px;'>Pos</th><th style='padding:6px 8px;'>NAV</th><th style='padding:6px 8px;'>Return</th><th style='padding:6px 8px;'>vs SPY</th></tr></thead>"
                + f"<tbody>{m_tr}</tbody></table>"
            )

        # ---------- WEEKLY REGIME META-WEIGHTS BLOCK (WEEKLY ONLY) ----------
        weekly_meta_html = ""
        if skind == "weekly" and regime_meta:
            wmap = regime_meta.get("weights_map") or {}
            top_w = sorted(wmap.items(), key=lambda kv: -float(kv[1]))[:6]
            w_chips = " · ".join(f"<strong>{_e(k)}</strong> {float(v):.2f}×" for k, v in top_w)
            weekly_meta_html = (
                _section_head("Regime Meta-Weights Calibration", regime_meta.get("active_regime_label") or "")
                + f"<div style='padding:8px 10px;background:#0f1d2b;border:1px solid #1e364d;border-radius:6px;font-size:12px;color:#d6e3f0;'>"
                + f"Active Regime: <strong style='color:#d4a448;'>{_e(regime_meta.get('active_regime_label') or regime_meta.get('active_regime') or 'Current')}</strong><br/>"
                + f"Top Weighted Desks: {w_chips or 'Default equal calibration'}</div>"
            )

        # ---------- SECTION 4: OPTIONS R:R & VOL EDGE SETUPS ----------
        opt_html = ""
        if opt_picks:
            o_rows_list: list[str] = []
            for o in opt_picks:
                rr_s = f"{float(o['rr']):.2f}×" if o.get("rr") else "-"
                iv_s = f"{float(o['iv30_pct']):.0f}%" if o.get("iv30_pct") is not None else "-"
                o_rows_list.append(
                    f"<tr>"
                    f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;'><strong style='color:#fff;'>{_e(o['ticker'])}</strong> <span style='color:#8ea4b8;font-size:11px;'>{_e(str(o['name'])[:22])}</span></td>"
                    f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#d4a448;font-size:11.5px;'>{_e(o['structure'])}</td>"
                    f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#34d399;font-weight:700;'>{rr_s}</td>"
                    f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#cbd5e1;font-size:11px;'>{o.get('dte') or '-'}D · IV {iv_s}</td>"
                    f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#8ea4b8;font-size:11px;'>{_e(str(o.get('why') or '')[:75])}</td>"
                    f"</tr>"
                )
            o_tr = "".join(o_rows_list)
            opt_html = (
                _section_head("Top Options R:R & Volatility Edge Setups", "Catalyst-guarded · TradeLab")
                + "<table style='width:100%;border-collapse:collapse;font-size:12px;background:#0f1d2b;'>"
                + "<thead><tr style='color:#8ea4b8;text-align:left;font-size:10.5px;'><th style='padding:6px 8px;'>Company</th><th style='padding:6px 8px;'>Playbook</th><th style='padding:6px 8px;'>R:R</th><th style='padding:6px 8px;'>DTE / IV</th><th style='padding:6px 8px;'>Edge</th></tr></thead>"
                + f"<tbody>{o_tr}</tbody></table>"
            )

        # ---------- SECTION 5: FRESH SEC FILINGS & UPCOMING CATALYSTS ----------
        sec_sorted = sorted(
            [dict(r) for r in recent_sec],
            key=lambda x: (0 if str(x["ticker"]).upper() in held_tickers else (1 if str(x["ticker"]).upper() in wl_tickers else 2)),
        )
        sec_li = "".join(
            f"<li style='margin-bottom:4px;color:#d6e3f0;'>"
            f"<strong style='color:#d4a448;'>[{_e(r['form_type'])}]</strong> "
            f"<strong style='color:#fff;'>{_e(r['ticker'])}</strong> ({_e(str(r.get('company_name') or '')[:26])})"
            f"{' <span style=\"color:#f87171;font-weight:700;\">[MY BOOK]</span>' if str(r['ticker']).upper() in held_tickers else (' <span style=\"color:#38bdf8;font-weight:700;\">[WATCH]</span>' if str(r['ticker']).upper() in wl_tickers else '')}"
            f" · {_e(r['filing_date'])}{(' — ' + _e(str(r['headline'])[:95])) if r.get('headline') else ''}</li>"
            for r in sec_sorted[:6]
        ) or "<li style='color:#8ea4b8;'>No new material 8-K/10-K/10-Q filings in the last window.</li>"

        cats_sorted = sorted(
            [dict(ev) for ev in catalysts],
            key=lambda x: (0 if str(x["ticker"]).upper() in held_tickers else 1, str(x["event_date"])),
        )
        cat_li = "".join(
            f"<li style='margin-bottom:4px;color:#d6e3f0;'><strong style='color:#d4a448;'>{_e(ev['event_date'])}</strong> · "
            f"<strong style='color:#fff;'>{_e(ev['ticker'])}</strong> ({_e(str(ev.get('name') or '')[:24])})"
            f"{' <span style=\"color:#f87171;font-weight:700;\">[MY BOOK]</span>' if str(ev['ticker']).upper() in held_tickers else ''}"
            f" [{_e(ev['event_type'])}] — {_e(str(ev.get('title') or '')[:95])}</li>"
            for ev in cats_sorted[:7]
        ) or "<li style='color:#8ea4b8;'>No binary catalysts scheduled in the next 14 days for your packs.</li>"

        # ---------- SECTION 6: TOP PERSONALIZED SIGNALS & SMART MONEY ----------
        cons_rows = ""
        for c in consensus:
            col = _pct_color(c["consensus_score"])
            held_tag = " <span style='color:#d4a448;font-size:10px;'>[HELD]</span>" if str(c["ticker"]).upper() in held_tickers else ""
            px_s = f"${float(c['spot_px']):.2f}" if c.get("spot_px") else "-"
            cons_rows += (
                f"<tr>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;'><strong style='color:#fff;'>{_e(c['ticker'])}</strong>{held_tag} <span style='color:#8ea4b8;font-size:11px;'>{_e(str(c.get('name') or '')[:24])}</span></td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#8ea4b8;font-size:11px;'>{_e(c['sector'])}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#cbd5e1;'>{px_s}</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:#e5edf5;font-size:11.5px;'>{c['bullish_desks']}B/{c['bearish_desks']}S ({c['desks_reporting']})</td>"
                f"<td style='padding:6px 8px;border-bottom:1px solid #1e364d;color:{col};font-weight:700;'>{c['consensus_score']:+.3f}</td>"
                f"</tr>"
            )
        if not cons_rows:
            cons_rows = "<tr><td colspan='5' style='padding:10px;color:#8ea4b8;'>No fresh consensus signals yet.</td></tr>"

        ins_rows = "".join(
            f"<li style='margin-bottom:4px;color:#d6e3f0;'><strong style='color:#34d399;'>{_e(cl['ticker'])}</strong> ({_e(name_map.get(str(cl['ticker']).upper(), '')[:24])}): "
            f"{cl['distinct_insiders']} insider(s) bought <strong>{_fmt_usd(cl['total_buy_usd'])}</strong> (latest {_e(cl['latest_buy_date'])})</li>"
            for cl in (ins_data.get("buy_clusters") or [])[:4]
        ) or "<li style='color:#8ea4b8;'>No new discretionary open-market buy clusters.</li>"

        f13_rows = "".join(
            f"<li style='margin-bottom:4px;color:#d6e3f0;'><strong style='color:#fff;'>{_e(cl['ticker'])}</strong> ({_e(name_map.get(str(cl['ticker']).upper(), '')[:24])}): "
            f"{cl['fund_count']} elite funds ({cl['funds_adding']} adding QoQ) · {_fmt_usd(cl['combined_value_usd'])}</li>"
            for cl in (f13_data.get("conviction_clusters") or [])[:4]
        ) or "<li style='color:#8ea4b8;'>No multi-fund clusters matched.</li>"

        # Dynamic, phone-glanceable subject line
        subj_bits = [f"BFC {session_label}"]
        if subject_pulse:
            subj_bits.append(subject_pulse)
        subj_bits.append(f"Book {nav_disp}")
        if skind == "premarket" and sells:
            subj_bits.append(f"{len(sells)} Book Alert{'s' if len(sells) != 1 else ''}")
        elif recent_activity:
            subj_bits.append(f"{len(recent_activity)} Trade{'s' if len(recent_activity) != 1 else ''}")
        elif model_rows:
            subj_bits.append(f"Top Model {_fmt_pct(model_rows[0]['return_pct'], 1)}")
        subject = " · ".join(subj_bits)

        html_body = f"""
        <div style="background:#08121b;color:#e5edf5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;padding:22px;max-width:760px;margin:0 auto;border:1px solid #1e364d;border-top:3px solid #d4a448;border-radius:10px;">
          <table style="width:100%;border-collapse:collapse;border-bottom:1px solid #1e364d;margin-bottom:14px;">
            <tr>
              <td style="padding-bottom:10px;width:48px;vertical-align:middle;">
                <img src="{base_url}/brand/budfox-icon-512.png" alt="Bud Fox Capital" width="40" height="40" style="display:block;border-radius:8px;border:1px solid rgba(212,164,72,0.45);" />
              </td>
              <td style="padding-bottom:10px;vertical-align:middle;">
                <div style="font-size:18px;font-weight:800;letter-spacing:0.06em;color:#fff;">BUD FOX CAPITAL</div>
                <div style="font-size:11px;color:#d4a448;text-transform:uppercase;letter-spacing:0.13em;margin-top:2px;">{_e(session_label)} · @{_e(user['handle'])}</div>
              </td>
              <td style="padding-bottom:10px;text-align:right;vertical-align:bottom;font-size:11px;color:#8ea4b8;">
                {now_et_str}
              </td>
            </tr>
          </table>

          {session_block_html}
          {macro_block_html}
          {my_book_html}
          {models_html}
          {weekly_meta_html}
          {opt_html}

          {_section_head("Fresh Material SEC Filings & Upcoming Catalysts", f"Next {cat_days} days")}
          <div style="font-size:11px;color:#38bdf8;font-weight:700;text-transform:uppercase;margin:4px 0;">Recent SEC 8-K / 10-K / 10-Q</div>
          <ul style="margin:0 0 8px 0;padding-left:18px;font-size:12px;">{sec_li}</ul>
          <div style="font-size:11px;color:#d4a448;font-weight:700;text-transform:uppercase;margin:8px 0 4px 0;">Upcoming Binary Catalysts</div>
          <ul style="margin:0;padding-left:18px;font-size:12px;">{cat_li}</ul>

          {_section_head("Top Personalized Consensus Signals", "4 Bullish + 4 Bearish")}
          <table style="width:100%;border-collapse:collapse;font-size:12px;background:#0f1d2b;">
            <thead><tr style="color:#8ea4b8;text-align:left;font-size:10.5px;"><th style="padding:6px 8px;">Company</th><th style="padding:6px 8px;">Sector</th><th style="padding:6px 8px;">Spot</th><th style="padding:6px 8px;">Desks</th><th style="padding:6px 8px;">Score</th></tr></thead>
            <tbody>{cons_rows}</tbody>
          </table>

          {_section_head("Smart Money Highlights", "Form 4 Insider Buys & Elite 13F")}
          <ul style="margin:0 0 6px 0;padding-left:18px;font-size:12px;">{ins_rows}</ul>
          <ul style="margin:0;padding-left:18px;font-size:12px;">{f13_rows}</ul>

          <div style="margin-top:22px;text-align:center;">
            <a href="{base_url}" style="display:inline-block;background:#d4a448;color:#08121b;font-weight:700;text-decoration:none;padding:10px 22px;border-radius:7px;font-size:13px;">Open Bud Fox Capital Terminal →</a>
          </div>
          <div style="margin-top:12px;font-size:11px;color:#647c94;text-align:center;">
            Private autonomous research &amp; execution terminal (bfcap.ai) · Packs: {_e(', '.join(user['universe_packs'] or []))}
          </div>
        </div>
        """

        return {
            "handle": user["handle"],
            "email": user["email"],
            "session_kind": skind,
            "subject": subject,
            "html": html_body,
            "counts": {
                "open_trades": len(open_trades),
                "recent_trades": len(recent_activity),
                "sell_alerts": len(sells),
                "options_edge": len(opt_picks),
                "sec_filings": len(sec_sorted[:6]),
                "consensus": len(consensus),
                "catalysts": len(catalysts),
                "models": len(model_rows),
            },
        }
    finally:
        if own_app_db and app_db is not None:
            try:
                app_db.close()
            except Exception:
                pass


def send_digest_via_resend(
    settings: Settings,
    admin_db: Database,
    handle: str | None = None,
    session_label: str = "Daily Briefing",
    *,
    app_db: Database | None = None,
) -> list[dict[str, Any]]:
    """Sends personalized session-aware digests via Resend HTTP API."""
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY is not configured in .env (set it to enable email delivery).")

    with admin_db.connection() as conn:
        if handle:
            rows = conn.execute(
                "SELECT handle, email FROM users WHERE handle = %s AND is_active AND email IS NOT NULL",
                (handle,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT handle, email FROM users WHERE is_active AND email IS NOT NULL ORDER BY created_at ASC"
            ).fetchall()

    results: list[dict[str, Any]] = []
    with httpx.Client(timeout=20.0) as client:
        for r in rows:
            digest = build_user_digest(
                admin_db,
                r["handle"],
                session_label=session_label,
                settings=settings,
                app_db=app_db,
            )
            resp = client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "from": settings.email_from,
                    "to": [r["email"]],
                    "subject": digest["subject"],
                    "html": digest["html"],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            results.append({
                "handle": r["handle"],
                "email": r["email"],
                "subject": digest["subject"],
                "resend_id": data.get("id"),
                "status": "sent",
            })
            log.info("Sent %s digest to %s (@%s)", session_label, r["email"], r["handle"])
    return results
