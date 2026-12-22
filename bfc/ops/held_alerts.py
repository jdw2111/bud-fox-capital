"""Zero-Noise Instant Event Alerts for Held Positions & Watchlist Only.

Monitors ONLY tickers the user actively holds in their Paper Book (`user_trades`)
or explicitly tracks in their Watchlists (`user_watchlist_items`), firing strictly
deduplicated alerts into `user_alerts` and dispatching an instant Resend email
(plus Telegram if configured) ONLY when brand-new material events occur:
  1. Intraday material SEC filing (8-K, 10-K, 10-Q, 13D, 13G, S-3) on a held/watched ticker
  2. Held options spread hitting >=60% Max Profit, <=7 DTE, or <=-50% two-sided OPRA stop
  3. Autonomous Mandate trade execution or auto-exit fills
"""

from __future__ import annotations

import html
import logging
import os
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.performance import fetch_user_paper_book

log = logging.getLogger("bfc.ops.held_alerts")
ET_TZ = ZoneInfo("America/New_York")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def build_held_alert_email_html(
    handle: str,
    alerts: list[dict[str, Any]],
    *,
    base_url: str = "https://bfcap.ai",
) -> tuple[str, str]:
    """Builds a concise, glanceable instant alert email for newly triggered held-position events."""
    now_et = datetime.now(timezone.utc).astimezone(ET_TZ).strftime("%b %d · %I:%M %p ET")
    tickers = sorted({str(a["ticker"]).upper() for a in alerts if a.get("ticker")})
    tkr_str = ", ".join(tickers[:4]) + (f" +{len(tickers) - 4}" if len(tickers) > 4 else "")
    subject = f"BFC Live Alert · {tkr_str} ({len(alerts)} event{'s' if len(alerts) != 1 else ''})"

    rows_html = ""
    for a in alerts:
        sev = str(a.get("severity") or "info").lower()
        badge_bg = "#7f1d1d" if sev == "critical" else ("#4a3510" if sev == "warn" else "#12344d")
        badge_fg = "#fecaca" if sev == "critical" else ("#f5c249" if sev == "warn" else "#7dd3fc")
        rows_html += (
            f"<tr>"
            f"<td style='padding:9px 10px;border-bottom:1px solid #1e364d;vertical-align:top;width:82px;'>"
            f"<span style='display:inline-block;padding:2px 7px;border-radius:4px;font-size:10px;font-weight:800;text-transform:uppercase;background:{badge_bg};color:{badge_fg};'>{_e(sev)}</span>"
            f"</td>"
            f"<td style='padding:9px 10px;border-bottom:1px solid #1e364d;vertical-align:top;'>"
            f"<div style='font-size:13px;font-weight:700;color:#ffffff;'>{_e(a['title'])}</div>"
            f"<div style='font-size:12px;color:#cbd5e1;margin-top:3px;line-height:1.4;'>{_e(a['detail'])}</div>"
            f"</td>"
            f"</tr>"
        )

    body_html = f"""
    <div style="background:#08121b;color:#e5edf5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;padding:20px;max-width:680px;margin:0 auto;border:1px solid #1e364d;border-top:3px solid #d4a448;border-radius:10px;">
      <table style="width:100%;border-collapse:collapse;border-bottom:1px solid #1e364d;margin-bottom:12px;">
        <tr>
          <td style="padding-bottom:8px;">
            <div style="font-size:16px;font-weight:800;letter-spacing:0.06em;color:#fff;">BUD FOX CAPITAL · INSTANT BOOK ALERT</div>
            <div style="font-size:11px;color:#d4a448;text-transform:uppercase;letter-spacing:0.1em;">Held Positions &amp; Watchlist Only · @{_e(handle)}</div>
          </td>
          <td style="padding-bottom:8px;text-align:right;vertical-align:bottom;font-size:11px;color:#8ea4b8;">{now_et}</td>
        </tr>
      </table>
      <table style="width:100%;border-collapse:collapse;background:#0f1d2b;border-radius:6px;">
        <tbody>{rows_html}</tbody>
      </table>
      <div style="margin-top:16px;text-align:center;">
        <a href="{_e(base_url)}" style="display:inline-block;background:#d4a448;color:#08121b;font-weight:700;text-decoration:none;padding:9px 20px;border-radius:7px;font-size:12.5px;">Open Bud Fox Terminal →</a>
      </div>
    </div>
    """
    return subject, body_html


def scan_and_dispatch_held_alerts(
    admin_db: Database,
    app_db: Database,
    settings: Settings,
    *,
    user_handle: str = "bud",
    send_email: bool = True,
    sec_lookback_hours: int = 6,
    auto_exec_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Scans held positions & watchlists for high-signal events, dedupes in `user_alerts`, and sends instant notifications."""
    today_et = datetime.now(timezone.utc).astimezone(ET_TZ).date().isoformat()
    with admin_db.connection() as conn:
        u = conn.execute(
            """
            SELECT u.id, u.handle, u.email, up.telegram_chat_id
            FROM users u
            JOIN user_profiles up ON up.user_id = u.id
            WHERE u.handle = %s AND u.is_active
            """,
            (user_handle,),
        ).fetchone()
    if not u:
        return {"skipped": True, "reason": f"user_not_found:{user_handle}", "new_alerts": 0}

    uid = u["id"]
    paper_book = fetch_user_paper_book(admin_db, app_db, uid)
    open_trades = [t for t in (paper_book.get("trades") or []) if t.get("status") == "open"]
    held_cids = {int(t["company_id"]): str(t["ticker"]).upper() for t in open_trades}

    with admin_db.connection() as conn:
        wl_rows = conn.execute(
            """
            SELECT DISTINCT wi.company_id, c.ticker
            FROM user_watchlist_items wi
            JOIN user_watchlists w ON w.id = wi.watchlist_id
            JOIN companies c ON c.id = wi.company_id
            WHERE w.user_id = %s
            """,
            (uid,),
        ).fetchall()
    wl_cids = {int(r["company_id"]): str(r["ticker"]).upper() for r in wl_rows}
    tracked_cids = list(set(held_cids.keys()) | set(wl_cids.keys()))

    candidates: list[dict[str, Any]] = []

    # 1. Autonomous execution / auto-close fill receipts
    if auto_exec_result and not auto_exec_result.get("skipped"):
        for ex in (auto_exec_result.get("auto_executed") or []):
            if ex.get("dry_run"):
                continue
            tkr = str(ex.get("ticker") or "").upper()
            tid = str(ex.get("trade_id") or ex.get("approval_id") or tkr)
            candidates.append({
                "company_id": None,
                "ticker": tkr,
                "alert_type": "auto_exec_open",
                "severity": "info",
                "title": f"Auto-Executed {tkr} ({str(ex.get('structure_kind') or '').replace('_', ' ')})",
                "detail": f"{ex.get('name') or tkr} · {ex.get('direction')} · ${float(ex.get('notional_usd') or 0):,.0f} @ ${float(ex.get('entry_px') or 0):.2f}. {ex.get('why') or ''}",
                "dedupe_key": f"auto_open:{tid}",
            })
        for cl in (auto_exec_result.get("auto_closed") or []):
            if cl.get("dry_run"):
                continue
            tkr = str(cl.get("ticker") or "").upper()
            tid = str(cl.get("trade_id") or tkr)
            rpct = cl.get("realized_pct")
            rr = cl.get("realized_r")
            candidates.append({
                "company_id": None,
                "ticker": tkr,
                "alert_type": "auto_exec_close",
                "severity": "warn" if (rpct is not None and float(rpct) < 0) else "info",
                "title": f"Auto-Closed {tkr} · {cl.get('action') or 'EXIT'}",
                "detail": f"Realized {float(rpct or 0):+.1f}% ({float(rr or 0):+.2f}R) per autonomous mandate risk rules.",
                "dedupe_key": f"auto_close:{tid}",
            })

    # 2. Intraday material SEC filings (8-K, 10-K, 10-Q, 13D, 13G, S-3) on Held or Watched names
    if tracked_cids:
        with admin_db.connection() as conn:
            sec_rows = conn.execute(
                """
                SELECT sf.company_id, c.ticker, c.name AS company_name,
                       sf.form_type, sf.accession_number, sf.filing_date,
                       e8.headline, e8.severity_flag
                FROM sec_filings sf
                JOIN companies c ON c.id = sf.company_id
                LEFT JOIN sec_8k_events e8
                       ON e8.company_id = sf.company_id AND e8.accession_number = sf.accession_number
                WHERE sf.company_id = ANY(%s)
                  AND sf.created_at >= now() - (%s * INTERVAL '1 hour')
                  AND sf.form_type IN ('8-K', '10-K', '10-Q', '13D', '13G', 'S-3')
                ORDER BY sf.created_at DESC
                LIMIT 15
                """,
                (tracked_cids, int(sec_lookback_hours)),
            ).fetchall()
        for r in sec_rows:
            cid = int(r["company_id"])
            tkr = str(r["ticker"]).upper()
            src_tag = "MY BOOK" if cid in held_cids else "WATCHLIST"
            sev = "critical" if (cid in held_cids and (r["form_type"] in ("8-K", "13D", "S-3") or r["severity_flag"] == "high")) else "warn"
            acc = str(r["accession_number"] or r["filing_date"])
            hl = f" — {str(r['headline'])[:140]}" if r.get("headline") else ""
            candidates.append({
                "company_id": cid,
                "ticker": tkr,
                "alert_type": "held_sec_filing",
                "severity": sev,
                "title": f"[{src_tag}] {tkr} ({r['company_name'] or tkr}) filed SEC {r['form_type']}",
                "detail": f"Filed {r['filing_date']}{hl}",
                "dedupe_key": f"held_sec:{tkr}:{r['form_type']}:{acc}",
            })

    # 3. Live OPRA options triggers on open spreads (60% Max Profit, <=7 DTE, or -50% two-sided stop)
    for t in open_trades:
        opt = t.get("options") if isinstance(t.get("options"), dict) else None
        if not opt or not opt.get("has_legs") or opt.get("live_quotes_matched", 0) < opt.get("legs_count", 1):
            continue
        tkr = str(t["ticker"]).upper()
        cid = int(t["company_id"])
        two_sided = all((l.get("live_bid") is not None and float(l["live_bid"]) > 0) for l in (opt.get("legs") or []))
        pct_max = opt.get("pct_of_max_profit")
        dte = opt.get("dte")
        opt_ret = float(opt.get("option_return_pct") or 0.0)
        pnl_usd = float(opt.get("option_pnl_usd") or 0.0)

        if two_sided and pct_max is not None and float(pct_max) >= 60.0:
            candidates.append({
                "company_id": cid,
                "ticker": tkr,
                "alert_type": "option_take_profit",
                "severity": "warn",
                "title": f"[MY BOOK] {tkr} spread hit {float(pct_max):.0f}% of Max Profit (+${abs(pnl_usd):,.0f})",
                "detail": f"{t['structure_kind'].replace('_', ' ')} marked ${opt['entry_net_px']:.2f} → ${opt['live_net_px']:.2f} ({opt_ret:+.1f}%). Consider banking gains before theta/reversal.",
                "dedupe_key": f"held_opt_tp:{t['id']}:{today_et}",
            })
        elif dte is not None and int(dte) <= 7:
            candidates.append({
                "company_id": cid,
                "ticker": tkr,
                "alert_type": "option_expiry_risk",
                "severity": "critical" if int(dte) <= 5 else "warn",
                "title": f"[MY BOOK] {tkr} spread at {int(dte)} DTE (Expiry {opt.get('expiry')})",
                "detail": f"Marked ${opt['entry_net_px']:.2f} → ${opt['live_net_px']:.2f} ({opt_ret:+.1f}%, {pnl_usd:+,.0f} USD). Approaching 5-DTE auto-exit window.",
                "dedupe_key": f"held_opt_dte:{t['id']}:{today_et}",
            })
        elif two_sided and opt_ret <= -50.0:
            candidates.append({
                "company_id": cid,
                "ticker": tkr,
                "alert_type": "option_stop_breach",
                "severity": "critical",
                "title": f"[MY BOOK] {tkr} spread breached -50% debit stop ({opt_ret:+.1f}%)",
                "detail": f"Live OPRA spread marked ${opt['entry_net_px']:.2f} → ${opt['live_net_px']:.2f} (${pnl_usd:+,.0f}, {dte} DTE). Review or let auto-mandate exit.",
                "dedupe_key": f"held_opt_stop:{t['id']}:{today_et}",
            })

    # Insert only brand-new deduped alerts into user_alerts
    newly_inserted: list[dict[str, Any]] = []
    if candidates:
        with admin_db.connection() as conn:
            for c in candidates:
                row = conn.execute(
                    """
                    INSERT INTO user_alerts (user_id, company_id, ticker, alert_type, severity, title, detail, dedupe_key)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (user_id, dedupe_key) DO NOTHING
                    RETURNING id
                    """,
                    (
                        uid,
                        c["company_id"],
                        c["ticker"],
                        c["alert_type"],
                        c["severity"],
                        c["title"][:180],
                        c["detail"][:360],
                        c["dedupe_key"][:120],
                    ),
                ).fetchone()
                if row:
                    newly_inserted.append({**c, "id": int(row["id"])})
            conn.commit()

    email_sent = False
    resend_id: str | None = None
    telegram_sent = False
    base_url = (os.environ.get("BFC_PUBLIC_BASE_URL") or settings.public_base_url or "https://bfcap.ai").rstrip("/")

    if newly_inserted and send_email and settings.resend_api_key and u.get("email"):
        try:
            subj, body_html = build_held_alert_email_html(user_handle, newly_inserted, base_url=base_url)
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    "https://api.resend.com/emails",
                    headers={
                        "Authorization": f"Bearer {settings.resend_api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "from": settings.email_from,
                        "to": [u["email"]],
                        "subject": subj,
                        "html": body_html,
                    },
                )
                resp.raise_for_status()
                resend_id = resp.json().get("id")
                email_sent = True
                log.info("Sent %d instant held-position alert(s) to %s", len(newly_inserted), u["email"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Held alert email failed for %s: %s", user_handle, exc)

    if newly_inserted and settings.telegram_bot_token and u.get("telegram_chat_id"):
        try:
            lines = [f"🚨 *Bud Fox Live Alert (@{user_handle})*"]
            for a in newly_inserted[:6]:
                lines.append(f"• *{a['title']}*\n  {a['detail'][:160]}")
            with httpx.Client(timeout=10.0) as client:
                client.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json={"chat_id": u["telegram_chat_id"], "text": "\n".join(lines), "parse_mode": "Markdown"},
                )
            telegram_sent = True
        except Exception as exc:  # noqa: BLE001
            log.warning("Held alert Telegram failed for %s: %s", user_handle, exc)

    return {
        "skipped": False,
        "handle": user_handle,
        "tracked_holdings": len(held_cids),
        "tracked_watchlist": len(wl_cids),
        "candidates_checked": len(candidates),
        "new_alerts": len(newly_inserted),
        "email_sent": email_sent,
        "resend_id": resend_id,
        "telegram_sent": telegram_sent,
        "alerts": newly_inserted,
    }
