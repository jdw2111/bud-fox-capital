"""Watchlists, Conviction-Flip Alert Engine & 60-Second Morning Executive Briefing ($0 LLM).

Provides:
  1. Per-user custom Watchlists enriched with live consensus, spot price, 5D/20D return, and next catalyst.
  2. Deterministic Alert Scanner (`scan_and_generate_alerts`) populating the top-bar Notification Bell
     for Conviction Flips, Extreme Threshold Crosses, 7D Catalyst Warnings, and Form 4 Insider Cluster Buys.
  3. 60-Second Morning Executive Tear Sheet (`build_morning_briefing`) unifying Macro/Credit/Stablecoin M2,
     Live 3-Account Alpaca Paper P&L, Top Stars-Aligned Calls, Today/7D Catalysts, Approvals & Alerts.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.alpaca import AlpacaAccountRouter
from bfc.ops.performance import fetch_desks_market_views


def _get_user_id(conn, handle: str):
    row = conn.execute("SELECT id FROM users WHERE handle = %s", (handle,)).fetchone()
    return row["id"] if row else None


def list_user_watchlists(db: Database, *, user_handle: str = "bud") -> list[dict[str, Any]]:
    """Returns all watchlists for `user_handle` with live consensus, price, returns & next catalyst."""
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        if not uid:
            return []
        wls = conn.execute(
            "SELECT id, name, description, color, created_at FROM user_watchlists WHERE user_id = %s ORDER BY id ASC",
            (uid,),
        ).fetchall()
        if not wls:
            return []
        wl_ids = [int(w["id"]) for w in wls]
        items = conn.execute(
            """
            SELECT wi.watchlist_id, wi.note, c.id AS company_id, c.ticker, c.name, c.sector, c.industry,
                   b_now.close::float8 AS latest_close,
                   CASE WHEN b5.close > 0 THEN ROUND(((b_now.close / b5.close) - 1.0) * 100.0, 2)::float8 END AS ret_5d_pct,
                   CASE WHEN b20.close > 0 THEN ROUND(((b_now.close / b20.close) - 1.0) * 100.0, 2)::float8 END AS ret_20d_pct,
                   sig.consensus_score::float8 AS consensus_score,
                   sig.bullish_desks, sig.bearish_desks, sig.desks_reporting,
                   ev.event_type AS next_event_type, ev.event_date AS next_event_date,
                   osurf.iv30_pct, osurf.iv_rank_52w
            FROM user_watchlist_items wi
            JOIN companies c ON c.id = wi.company_id
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1) b_now ON true
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 5 LIMIT 1) b5 ON true
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 20 LIMIT 1) b20 ON true
            LEFT JOIN v_user_consensus_signals sig ON sig.company_id = c.id AND sig.user_id = %s
            LEFT JOIN LATERAL (
                SELECT event_type, event_date FROM corporate_events
                WHERE company_id = c.id AND event_date >= CURRENT_DATE
                ORDER BY event_date ASC LIMIT 1
            ) ev ON true
            LEFT JOIN LATERAL (
                SELECT ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = c.id ORDER BY trade_date DESC LIMIT 1
            ) osurf ON true
            WHERE wi.watchlist_id = ANY(%s)
            ORDER BY ABS(COALESCE(sig.consensus_score, 0)) DESC, c.ticker ASC
            """,
            (uid, wl_ids),
        ).fetchall()

    by_wl: dict[int, list[dict[str, Any]]] = {wid: [] for wid in wl_ids}
    for r in items:
        d = dict(r)
        if d.get("next_event_date"):
            d["next_event_date"] = str(d["next_event_date"])
        by_wl[int(r["watchlist_id"])].append(d)

    return [
        {
            "id": int(w["id"]),
            "name": w["name"],
            "description": w["description"],
            "color": w["color"],
            "items": by_wl.get(int(w["id"]), []),
        }
        for w in wls
    ]


def create_watchlist(
    db: Database,
    *,
    user_handle: str,
    name: str,
    description: str = "",
    color: str = "#f5c249",
    tickers: list[str] | None = None,
) -> dict[str, Any]:
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        if not uid:
            raise ValueError(f"User '{user_handle}' not found")
        row = conn.execute(
            """
            INSERT INTO user_watchlists (user_id, name, description, color)
            VALUES (%s, %s, %s, %s)
            RETURNING id, name, description, color
            """,
            (uid, name.strip(), description.strip(), color.strip() or "#f5c249"),
        ).fetchone()
        assert row is not None
        wid = int(row["id"])
        if tickers:
            norm = [t.strip().upper() for t in tickers if t.strip()]
            if norm:
                conn.execute(
                    """
                    INSERT INTO user_watchlist_items (watchlist_id, company_id)
                    SELECT %s, id FROM companies WHERE ticker = ANY(%s)
                    ON CONFLICT DO NOTHING
                    """,
                    (wid, norm),
                )
        conn.commit()
    return dict(row)


def add_watchlist_ticker(db: Database, *, user_handle: str, watchlist_id: int, ticker: str, note: str = "") -> dict[str, Any]:
    sym = ticker.strip().upper()
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        wl = conn.execute(
            "SELECT id, name FROM user_watchlists WHERE id = %s AND user_id = %s",
            (watchlist_id, uid),
        ).fetchone()
        if not wl:
            raise ValueError("Watchlist not found")
        comp = conn.execute("SELECT id, ticker FROM companies WHERE ticker = %s", (sym,)).fetchone()
        if not comp:
            raise ValueError(f"Ticker '{sym}' not found in universe")
        conn.execute(
            """
            INSERT INTO user_watchlist_items (watchlist_id, company_id, note)
            VALUES (%s, %s, %s)
            ON CONFLICT (watchlist_id, company_id) DO UPDATE SET note = EXCLUDED.note
            """,
            (watchlist_id, comp["id"], note.strip()),
        )
        conn.commit()
    return {"watchlist_id": watchlist_id, "watchlist_name": wl["name"], "ticker": sym}


def remove_watchlist_ticker(db: Database, *, user_handle: str, watchlist_id: int, ticker: str) -> bool:
    sym = ticker.strip().upper()
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        res = conn.execute(
            """
            DELETE FROM user_watchlist_items wi
            USING user_watchlists w, companies c
            WHERE wi.watchlist_id = w.id
              AND wi.company_id = c.id
              AND w.id = %s AND w.user_id = %s AND c.ticker = %s
            """,
            (watchlist_id, uid, sym),
        )
        conn.commit()
    return (res.rowcount or 0) > 0


def scan_and_generate_alerts(db: Database, *, user_handle: str = "bud") -> dict[str, Any]:
    """Deterministically scans for Conviction Flips, Extreme Thresholds, 7D Catalysts & Insider Buys."""
    today_str = date.today().isoformat()
    inserted = 0
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        if not uid:
            return {"inserted": 0}

        def _ins(cid: int | None, ticker: str, atype: str, sev: str, title: str, detail: str, dedupe: str) -> None:
            nonlocal inserted
            r = conn.execute(
                """
                INSERT INTO user_alerts (user_id, company_id, ticker, alert_type, severity, title, detail, dedupe_key)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (user_id, dedupe_key) DO NOTHING
                RETURNING id
                """,
                (uid, cid, ticker, atype, sev, title[:180], detail[:360], dedupe[:120]),
            ).fetchone()
            if r:
                inserted += 1

        # 1. Extreme Stars-Aligned Consensus Threshold Crosses (|score| >= 0.65)
        top_sig = conn.execute(
            """
            SELECT s.company_id, s.ticker, s.sector, s.bullish_desks, s.bearish_desks,
                   s.desks_reporting, s.consensus_score::float8 AS score
            FROM v_user_consensus_signals s
            WHERE s.user_id = %s AND ABS(s.consensus_score) >= 0.65 AND s.desks_reporting >= 10
            ORDER BY ABS(s.consensus_score) DESC
            LIMIT 8
            """,
            (uid,),
        ).fetchall()
        for s in top_sig:
            side = "BULLISH" if s["score"] > 0 else "BEARISH"
            _ins(
                int(s["company_id"]),
                s["ticker"],
                "threshold_cross",
                "warn" if abs(s["score"]) >= 0.72 else "info",
                f"{s['ticker']} High-Conviction {side} ({s['score']:+.3f})",
                f"{s['bullish_desks']}B / {s['bearish_desks']}S across {s['desks_reporting']} desks ({s['sector']}).",
                f"thresh:{s['ticker']}:{side}:{today_str}",
            )

        # 2. Desk Conviction Flips (latest verdict vs previous verdict on the same desk flipped sign!)
        flips = conn.execute(
            """
            WITH ranked AS (
                SELECT v.company_id, c.ticker, v.desk_code, dr.name AS desk_name,
                       v.stance, v.as_of_ts,
                       LAG(v.stance) OVER (PARTITION BY v.company_id, v.desk_code ORDER BY v.as_of_ts ASC) AS prev_stance,
                       ROW_NUMBER() OVER (PARTITION BY v.company_id, v.desk_code ORDER BY v.as_of_ts DESC) AS rn
                FROM desk_verdicts v
                JOIN companies c ON c.id = v.company_id
                JOIN desk_registry dr ON dr.code = v.desk_code
                WHERE v.as_of_ts >= now() - INTERVAL '14 days'
            )
            SELECT company_id, ticker, desk_code, desk_name, prev_stance, stance, as_of_ts::date AS d
            FROM ranked
            WHERE rn = 1 AND prev_stance IS NOT NULL
              AND ((prev_stance > 0 AND stance < 0) OR (prev_stance < 0 AND stance > 0))
            ORDER BY as_of_ts DESC
            LIMIT 10
            """
        ).fetchall()
        for f in flips:
            _ins(
                int(f["company_id"]),
                f["ticker"],
                "conviction_flip",
                "warn",
                f"{f['ticker']} Desk Flip on {f['desk_name']} ({f['prev_stance']:+d} → {f['stance']:+d})",
                f"{f['desk_name']} reversed conviction on {f['ticker']} as of {f['d']}.",
                f"flip:{f['ticker']}:{f['desk_code']}:{f['d']}",
            )

        # 3. Upcoming 7D Catalyst Warnings on Watchlist OR Held Model Portfolio names
        cats = conn.execute(
            """
            WITH tracked AS (
                SELECT company_id, 'Watchlist' AS src FROM user_watchlist_items wi
                JOIN user_watchlists w ON w.id = wi.watchlist_id WHERE w.user_id = %s
                UNION
                SELECT company_id, 'Active Model' AS src FROM model_portfolio_positions WHERE status = 'open'
            )
            SELECT DISTINCT ON (ce.company_id, ce.event_date)
                   ce.company_id, c.ticker, ce.event_type, ce.title, ce.event_date,
                   (ce.event_date - CURRENT_DATE) AS days_until, t.src
            FROM corporate_events ce
            JOIN companies c ON c.id = ce.company_id
            JOIN tracked t ON t.company_id = ce.company_id
            WHERE ce.event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 7
            ORDER BY ce.company_id, ce.event_date ASC
            LIMIT 12
            """,
            (uid,),
        ).fetchall()
        for ev in cats:
            _ins(
                int(ev["company_id"]),
                ev["ticker"],
                "catalyst_warning",
                "critical" if int(ev["days_until"] or 0) <= 3 else "warn",
                f"{ev['ticker']} {ev['event_type'].upper()} in T-{ev['days_until']}d ({ev['src']})",
                f"{ev['title']} scheduled for {ev['event_date']}.",
                f"cat:{ev['ticker']}:{ev['event_type']}:{ev['event_date']}",
            )

        # 4. Large Recent Discretionary Insider Buys (Form 4 >= $250K)
        insiders = conn.execute(
            """
            SELECT it.company_id, c.ticker, it.insider_name, it.insider_title,
                   it.dollar_value_usd::float8 AS val_usd, it.transaction_date
            FROM insider_transactions it
            JOIN companies c ON c.id = it.company_id
            WHERE it.tx_code = 'P' AND NOT it.is_10b5_1
              AND it.dollar_value_usd >= 250000
              AND it.transaction_date >= CURRENT_DATE - 14
            ORDER BY it.dollar_value_usd DESC
            LIMIT 6
            """
        ).fetchall()
        for ins in insiders:
            _ins(
                int(ins["company_id"]),
                ins["ticker"],
                "insider_cluster",
                "info",
                f"{ins['ticker']} Form 4 Insider Buy: ${ins['val_usd']:,.0f}",
                f"{ins['insider_name']} ({ins['insider_title'] or 'Insider'}) bought ${ins['val_usd']:,.0f} on {ins['transaction_date']}.",
                f"f4:{ins['ticker']}:{ins['transaction_date']}:{int(ins['val_usd'])}",
            )

        conn.commit()
    return {"inserted": inserted}


def list_user_alerts(db: Database, *, user_handle: str = "bud", limit: int = 40) -> dict[str, Any]:
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        if not uid:
            return {"unread_count": 0, "alerts": []}
        rows = conn.execute(
            """
            SELECT id, ticker, alert_type, severity, title, detail, is_read, created_at
            FROM user_alerts
            WHERE user_id = %s
            ORDER BY is_read ASC, created_at DESC
            LIMIT %s
            """,
            (uid, limit),
        ).fetchall()
        unread = conn.execute(
            "SELECT COUNT(*) AS cnt FROM user_alerts WHERE user_id = %s AND is_read = false",
            (uid,),
        ).fetchone()
    return {
        "unread_count": int(unread["cnt"] or 0) if unread else 0,
        "alerts": [dict(r) for r in rows],
    }


def mark_alerts_read(db: Database, *, user_handle: str = "bud", alert_id: int | None = None) -> int:
    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)
        if not uid:
            return 0
        if alert_id is not None:
            res = conn.execute(
                "UPDATE user_alerts SET is_read = true WHERE user_id = %s AND id = %s",
                (uid, alert_id),
            )
        else:
            res = conn.execute(
                "UPDATE user_alerts SET is_read = true WHERE user_id = %s AND is_read = false",
                (uid,),
            )
        conn.commit()
    return int(res.rowcount or 0)


def build_morning_briefing(
    db: Database,
    settings: Settings,
    *,
    user_handle: str = "bud",
    app_db: Database | None = None,
) -> dict[str, Any]:
    """Builds the 60-second Executive Command Center payload across Market Tape, My Book Co-Pilot,
    Pending Decisions, Model Portfolios, Options Edge Radar, Fresh SEC Filings, Top Ideas & Watchlists.
    """
    mv = fetch_desks_market_views(db)
    alp = AlpacaAccountRouter.for_user(settings, db, user_handle=user_handle).get_all_accounts_summary()
    watchlists = list_user_watchlists(db, user_handle=user_handle)
    alerts = list_user_alerts(db, user_handle=user_handle, limit=12)

    wl_tickers = {
        str(it.get("ticker") or "").upper()
        for wl in watchlists
        for it in (wl.get("items") or [])
    }

    with db.connection() as conn:
        uid = _get_user_id(conn, user_handle)

        # Live Market Tape benchmarks (SPY, QQQ, IWM, TLT, GLD)
        tape_rows = conn.execute(
            """
            SELECT c.ticker, c.name,
                   b0.close::float8 AS close,
                   CASE WHEN b1.close > 0 THEN ROUND(((b0.close / b1.close) - 1.0) * 100.0, 2)::float8 END AS chg_1d_pct,
                   CASE WHEN b5.close > 0 THEN ROUND(((b0.close / b5.close) - 1.0) * 100.0, 2)::float8 END AS chg_5d_pct
            FROM companies c
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1) b0 ON true
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 1 LIMIT 1) b1 ON true
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC OFFSET 5 LIMIT 1) b5 ON true
            WHERE c.ticker = ANY(%s) AND b0.close IS NOT NULL
            """,
            (["SPY", "QQQ", "IWM", "TLT", "GLD"],),
        ).fetchall()
        tape_order = {"SPY": 0, "QQQ": 1, "IWM": 2, "TLT": 3, "GLD": 4}
        market_tape = sorted([dict(r) for r in tape_rows], key=lambda x: tape_order.get(x["ticker"], 9))

        top_bulls = conn.execute(
            """
            SELECT s.ticker, c.name, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                   s.consensus_score::float8 AS score, b.close::float8 AS close,
                   osurf.iv30_pct, osurf.iv_rank_52w,
                   ev.event_date AS next_event_date, ev.event_type AS next_event_type,
                   lead.summary AS lead_thesis, lead.desk_code AS lead_desk,
                   bc.summary AS bear_critic_thesis, bc.stance AS bear_critic_stance
            FROM v_user_consensus_signals s
            JOIN companies c ON c.id = s.company_id
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = s.company_id ORDER BY ts DESC LIMIT 1) b ON true
            LEFT JOIN LATERAL (
                SELECT ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = s.company_id ORDER BY trade_date DESC LIMIT 1
            ) osurf ON true
            LEFT JOIN LATERAL (
                SELECT event_date, event_type FROM corporate_events
                WHERE company_id = s.company_id AND event_date >= CURRENT_DATE
                ORDER BY event_date ASC LIMIT 1
            ) ev ON true
            LEFT JOIN LATERAL (
                SELECT summary, desk_code FROM v_latest_fresh_verdicts
                WHERE company_id = s.company_id AND stance > 0 AND desk_code <> 'bear_critic'
                ORDER BY verified_provenance DESC, confidence DESC LIMIT 1
            ) lead ON true
            LEFT JOIN LATERAL (
                SELECT summary, stance FROM v_latest_fresh_verdicts
                WHERE company_id = s.company_id AND desk_code = 'bear_critic'
                ORDER BY as_of_ts DESC LIMIT 1
            ) bc ON true
            WHERE s.user_id = %s AND s.consensus_score > 0
            ORDER BY s.consensus_score DESC
            LIMIT 8
            """,
            (uid,),
        ).fetchall()
        top_bears = conn.execute(
            """
            SELECT s.ticker, c.name, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                   s.consensus_score::float8 AS score, b.close::float8 AS close,
                   osurf.iv30_pct, osurf.iv_rank_52w,
                   ev.event_date AS next_event_date, ev.event_type AS next_event_type,
                   lead.summary AS lead_thesis, lead.desk_code AS lead_desk,
                   bc.summary AS bear_critic_thesis, bc.stance AS bear_critic_stance
            FROM v_user_consensus_signals s
            JOIN companies c ON c.id = s.company_id
            LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = s.company_id ORDER BY ts DESC LIMIT 1) b ON true
            LEFT JOIN LATERAL (
                SELECT ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = s.company_id ORDER BY trade_date DESC LIMIT 1
            ) osurf ON true
            LEFT JOIN LATERAL (
                SELECT event_date, event_type FROM corporate_events
                WHERE company_id = s.company_id AND event_date >= CURRENT_DATE
                ORDER BY event_date ASC LIMIT 1
            ) ev ON true
            LEFT JOIN LATERAL (
                SELECT summary, desk_code FROM v_latest_fresh_verdicts
                WHERE company_id = s.company_id AND stance < 0 AND desk_code <> 'bear_critic'
                ORDER BY verified_provenance DESC, confidence DESC LIMIT 1
            ) lead ON true
            LEFT JOIN LATERAL (
                SELECT summary, stance FROM v_latest_fresh_verdicts
                WHERE company_id = s.company_id AND desk_code = 'bear_critic'
                ORDER BY as_of_ts DESC LIMIT 1
            ) bc ON true
            WHERE s.user_id = %s AND s.consensus_score < 0
            ORDER BY s.consensus_score ASC
            LIMIT 8
            """,
            (uid,),
        ).fetchall()
        upcoming_7d = conn.execute(
            """
            WITH dedup AS (
                SELECT DISTINCT ON (ce.company_id, ce.event_type)
                       ce.company_id, ce.event_type, ce.title, ce.event_date, ce.external_id
                FROM corporate_events ce
                WHERE ce.event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 7
                ORDER BY ce.company_id, ce.event_type, (ce.external_id LIKE 'fmp_earn_%%') DESC, ce.event_date ASC
            )
            SELECT c.ticker, c.name, c.sector, ce.event_type, ce.title, ce.event_date,
                   (ce.event_date - CURRENT_DATE) AS days_until,
                   EXISTS (
                       SELECT 1 FROM model_portfolio_positions mp
                       WHERE mp.company_id = c.id AND mp.status = 'open'
                   ) AS held_in_model
            FROM dedup ce
            JOIN companies c ON c.id = ce.company_id
            ORDER BY held_in_model DESC, ce.event_date ASC, c.ticker ASC
            LIMIT 14
            """
        ).fetchall()
        pending_approvals = conn.execute(
            """
            SELECT a.id, c.ticker, c.name, c.sector,
                   a.proposed_structure->>'structure_kind' AS structure_kind,
                   a.proposed_structure->>'desks_aligned' AS aligned,
                   (a.proposed_structure->>'consensus_score')::float8 AS score,
                   (a.proposed_structure->>'max_risk_pct')::float8 AS max_risk_pct,
                   (a.proposed_structure->>'target_rr')::float8 AS target_rr,
                   (a.proposed_structure->>'est_max_gain_usd')::float8 AS est_max_gain_usd,
                   (a.proposed_structure->>'est_max_loss_usd')::float8 AS est_max_loss_usd,
                   a.proposed_structure->>'rationale' AS rationale,
                   a.proposed_structure AS proposed_structure,
                   a.expires_at
            FROM trade_approvals a
            JOIN companies c ON c.id = a.company_id
            WHERE a.user_id = %s AND a.decision = 'pending'
            ORDER BY a.created_at DESC
            LIMIT 10
            """,
            (uid,),
        ).fetchall()
        recent_sec_rows = conn.execute(
            """
            SELECT c.ticker, c.name AS company_name, c.sector, sf.form_type, sf.filing_date,
                   sf.source_url, sf.created_at,
                   e8.event_category, e8.severity_flag, e8.headline
            FROM sec_filings sf
            JOIN companies c ON c.id = sf.company_id
            LEFT JOIN sec_8k_events e8
                   ON e8.company_id = sf.company_id AND e8.accession_number = sf.accession_number
            ORDER BY sf.filing_date DESC, sf.created_at DESC
            LIMIT 12
            """
        ).fetchall()
        cov_row = conn.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM companies WHERE is_active) AS total_symbols,
                (SELECT COUNT(DISTINCT company_id) FROM v_latest_fresh_verdicts) AS covered_symbols,
                (SELECT COUNT(*) FROM v_latest_fresh_verdicts) AS fresh_verdicts,
                (SELECT COUNT(*) FROM trade_approvals WHERE user_id = %s AND decision = 'pending') AS pending_approvals_total
            """,
            (uid,),
        ).fetchone()
        regime_row = None
        try:
            regime_row = conn.execute(
                """
                SELECT obs_date, regime_label, hy_oas_pct::float8 AS hy_oas, vix::float8 AS vix,
                       yield_curve_10y2y::float8 AS yield_curve_10y2y,
                       dgs10::float8 AS dgs10, spread_phase,
                       capitulation_index::float8 AS capitulation_index, summary
                FROM macro_regime_daily
                ORDER BY obs_date DESC
                LIMIT 1
                """
            ).fetchone()
        except Exception:
            regime_row = None

    # Portfolio Co-Pilot live summary (My Book Health, Sells/Trims, Diversifying Buys)
    advisor_summary: dict[str, Any] | None = None
    held_my_book_tickers: set[str] = set()
    if uid and app_db is not None:
        try:
            from bfc.ops.portfolio_advisor import build_portfolio_advisor

            nav_override = None
            for acc in (alp.get("accounts") or []):
                if acc.get("configured") and acc.get("bound_model") == "manual" and acc.get("equity_usd"):
                    nav_override = float(acc["equity_usd"])
                    break
            adv = build_portfolio_advisor(db, app_db, user_id=uid, nav_override_usd=nav_override)
            held_my_book_tickers = (
                {str(a["ticker"]).upper() for a in (adv.get("recommended_sells") or [])}
                | {str(h["ticker"]).upper() for h in (adv.get("hold_strong") or [])}
            )
            advisor_summary = {
                "preset_label": (adv.get("preferences") or {}).get("label"),
                "max_sector_pct": (adv.get("preferences") or {}).get("max_sector_pct"),
                "max_risk_per_trade_pct": (adv.get("preferences") or {}).get("max_risk_per_trade_pct"),
                "metrics": adv.get("metrics") or {},
                "next_action_headline": (adv.get("playbook") or {}).get("next_action_headline"),
                "cadence_title": (adv.get("playbook") or {}).get("cadence_title"),
                "recommended_sells": (adv.get("recommended_sells") or [])[:4],
                "total_sells": len(adv.get("recommended_sells") or []),
                "hold_strong_count": len(adv.get("hold_strong") or []),
                "recommended_buys": (adv.get("recommended_buys") or [])[:4],
            }
        except Exception:
            advisor_summary = None

    # Automated Model Portfolios live leaderboard
    model_leaderboard: list[dict[str, Any]] = []
    try:
        from bfc.ops.model_portfolios import fetch_model_portfolios_overview

        mp_ov = fetch_model_portfolios_overview(db)
        for p in (mp_ov.get("portfolios") or []):
            if not p.get("is_active", True):
                continue
            pm = p.get("metrics") or {}
            pr = p.get("rules") or {}
            model_leaderboard.append(
                {
                    "code": p.get("code"),
                    "name": p.get("name"),
                    "style_badge": p.get("style_badge"),
                    "instrument_mode": pr.get("instrument_mode") or p.get("instrument_mode"),
                    "open_positions": pm.get("open_positions", 0),
                    "closed_trades": pm.get("closed_trades", 0),
                    "nav_usd": pm.get("nav_usd", 100000.0),
                    "return_pct": pm.get("total_return_pct", 0.0),
                    "alpha_vs_spy_pct": pm.get("alpha_vs_spy_pct"),
                    "win_rate_pct": pm.get("win_rate_pct"),
                }
            )
        model_leaderboard.sort(key=lambda x: -(float(x.get("return_pct") or 0.0)))
    except Exception:
        model_leaderboard = []

    # Top Options Edge Radar (cached fast multi-strategy picks)
    options_edge: list[dict[str, Any]] = []
    try:
        from bfc.ops.options_scanner import scan_options_opportunities

        seen_opt_tkrs: set[str] = set()
        for strat, strat_label, vf in (
            ("call_spread", "Bull Call Spread", "smart"),
            ("put_spread", "Bear Put Spread", "smart"),
            ("iron_condor", "Iron Condor (Rich Vol)", "rich"),
        ):
            sc = scan_options_opportunities(
                db, strategy=strat, user_handle=user_handle, min_rr=1.5 if strat != "iron_condor" else 0.35,
                direction="aligned" if strat != "iron_condor" else "any", vol_filter=vf, avoid_catalyst=True, limit=6,
            )
            added = 0
            for op in (sc.get("opportunities") or []):
                tkr = str(op.get("ticker") or "").upper()
                if not tkr or tkr in seen_opt_tkrs:
                    continue
                seen_opt_tkrs.add(tkr)
                options_edge.append(
                    {
                        "ticker": tkr,
                        "name": op.get("name") or op.get("company_name") or tkr,
                        "sector": op.get("sector") or "",
                        "strategy": strat,
                        "strategy_label": op.get("structure") or strat_label,
                        "score": op.get("edge_score"),
                        "rr_ratio": op.get("rr"),
                        "spot": op.get("spot_px"),
                        "dte": op.get("dte"),
                        "iv30_pct": op.get("iv30_pct"),
                        "vrp_pts": op.get("vrp_pts"),
                        "iv_rank_52w": op.get("iv_rank_52w"),
                        "consensus_score": op.get("consensus_score"),
                        "headline": op.get("why") or "",
                        "in_my_book": tkr in held_my_book_tickers,
                    }
                )
                added += 1
                if added >= 2:
                    break
    except Exception:
        options_edge = []

    macro_regime_info: dict[str, Any] = {}
    if regime_row:
        rdict = dict(regime_row)
        vix_v = float(rdict.get("vix") or 18.0)
        hy_v = float(rdict.get("hy_oas") or 3.5)
        reg_lbl = str(rdict.get("regime_label") or "")
        # Transparent exposure dial (40% defensive -> 85% risk-on)
        exp_pct = 70
        if reg_lbl == "recession_watch" or vix_v >= 25 or hy_v >= 5.0:
            exp_pct = 40
        elif reg_lbl == "credit_stress" or vix_v >= 20 or hy_v >= 4.2:
            exp_pct = 55
        elif reg_lbl == "risk_on" and vix_v < 16 and hy_v < 3.5:
            exp_pct = 85
        macro_regime_info = {
            **rdict,
            "obs_date": str(rdict["obs_date"]),
            "suggested_exposure_pct": exp_pct,
        }

    def _ser_idea(r: Any) -> dict[str, Any]:
        d = dict(r)
        if d.get("next_event_date"):
            d["next_event_date"] = str(d["next_event_date"])
        d["in_my_book"] = str(d.get("ticker") or "").upper() in held_my_book_tickers
        return d

    return {
        "as_of_date": date.today().isoformat(),
        "user_handle": user_handle,
        "coverage": dict(cov_row) if cov_row else {},
        "market_tape": market_tape,
        "market_regime": mv.get("summary") or {},
        "macro_regime_daily": macro_regime_info,
        "macro_strip": mv.get("macro") or {},
        "alpaca_accounts": alp,
        "portfolio_advisor": advisor_summary,
        "model_portfolios": model_leaderboard,
        "options_edge": options_edge,
        "recent_sec_filings": [
            {
                "ticker": r["ticker"],
                "company_name": r["company_name"],
                "sector": r["sector"],
                "form_type": r["form_type"],
                "filing_date": str(r["filing_date"]),
                "source_url": r["source_url"],
                "event_category": r["event_category"],
                "severity_flag": r["severity_flag"],
                "headline": r["headline"],
                "in_my_book": str(r["ticker"]).upper() in held_my_book_tickers,
                "in_watchlist": str(r["ticker"]).upper() in wl_tickers,
            }
            for r in recent_sec_rows
        ],
        "top_bulls": [_ser_idea(r) for r in top_bulls],
        "top_bears": [_ser_idea(r) for r in top_bears],
        "upcoming_7d_catalysts": [
            {
                **dict(r),
                "event_date": str(r["event_date"]),
                "held_in_my_book": str(r["ticker"]).upper() in held_my_book_tickers,
            }
            for r in upcoming_7d
        ],
        "pending_approvals": [
            {**dict(r), "expires_at": r["expires_at"].isoformat() if r.get("expires_at") else None}
            for r in pending_approvals
        ],
        "watchlists": watchlists,
        "alerts": alerts,
    }
