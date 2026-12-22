"""Portfolio-aware trade advisor & rebalance co-pilot for My Book.

Evaluates a user's current open holdings (`user_trades`) against live consensus
signals, market prices, options volatility, upcoming corporate catalysts, and
user-defined portfolio preferences (default: Capital-Preserving Alpha).

Produces:
  1. Portfolio Health Score (0-100), grade, and sector / direction / cash diagnostics.
  2. Personalized Trade Cadence & Sizing Playbook tailored to the user's preset & book.
  3. Recommended Sells, Trims & Hedges on current holdings (thesis flip, stop breach,
     +2R profit lock-in, sector concentration trim, binary catalyst hedge, DTE roll).
  4. Portfolio-Aware Buy & Replacement Recommendations that exclude already-held names,
     avoid overweight sectors, balance net directional exposure, prefer defined-risk
     structures when preserving capital, and size each idea to the user's risk budget.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID

from bfc.db import Database
from bfc.ops.performance import fetch_user_paper_book

DEFAULT_NAV_USD = 100_000.0

PORTFOLIO_PRESETS: dict[str, dict[str, Any]] = {
    "capital_preservation_alpha": {
        "preset": "capital_preservation_alpha",
        "label": "Capital-Preserving Alpha",
        "tagline": "Maximize risk-adjusted returns while protecting downside via strict sector caps, defined-risk spreads, 20% cash ballast & -1R/+2R discipline.",
        "target_positions": 15,
        "min_positions": 12,
        "max_positions": 18,
        "max_sector_pct": 25.0,
        "max_single_pct": 8.0,
        "min_cash_pct": 20.0,
        "max_risk_per_trade_pct": 1.25,
        "stop_loss_r": -1.0,
        "take_profit_r": 2.0,
        "min_consensus_hold": 0.25,
        "min_consensus_buy": 0.55,
        "catalyst_guard_days": 10,
        "instrument_pref": "balanced_defined_risk",
        "cadence": "weekly",
        "target_net_min": 15.0,
        "target_net_max": 55.0,
        "max_new_trades_per_week": 3,
    },
    "balanced_growth": {
        "preset": "balanced_growth",
        "label": "Balanced Compounding Growth",
        "tagline": "Higher long beta (30%-75% net long) across 15-20 names with 30% sector caps and 10% cash reserve.",
        "target_positions": 18,
        "min_positions": 14,
        "max_positions": 22,
        "max_sector_pct": 30.0,
        "max_single_pct": 10.0,
        "min_cash_pct": 10.0,
        "max_risk_per_trade_pct": 1.5,
        "stop_loss_r": -1.25,
        "take_profit_r": 2.5,
        "min_consensus_hold": 0.20,
        "min_consensus_buy": 0.50,
        "catalyst_guard_days": 7,
        "instrument_pref": "balanced_defined_risk",
        "cadence": "weekly",
        "target_net_min": 30.0,
        "target_net_max": 75.0,
        "max_new_trades_per_week": 4,
    },
    "high_conviction_sniper": {
        "preset": "high_conviction_sniper",
        "label": "High-Conviction Sniper",
        "tagline": "Concentrated 8-12 highest-conviction setups (>=0.62 consensus) with wider single-name room and active rotation.",
        "target_positions": 10,
        "min_positions": 8,
        "max_positions": 12,
        "max_sector_pct": 35.0,
        "max_single_pct": 12.0,
        "min_cash_pct": 15.0,
        "max_risk_per_trade_pct": 1.5,
        "stop_loss_r": -1.0,
        "take_profit_r": 2.5,
        "min_consensus_hold": 0.30,
        "min_consensus_buy": 0.62,
        "catalyst_guard_days": 7,
        "instrument_pref": "balanced_defined_risk",
        "cadence": "weekly",
        "target_net_min": 20.0,
        "target_net_max": 70.0,
        "max_new_trades_per_week": 3,
    },
    "defensive_income": {
        "preset": "defensive_income",
        "label": "Defensive Capital Shield",
        "tagline": "Strict drawdown control: 30% cash floor, 20% sector cap, 1% max risk/trade, defined-risk spreads & balanced hedges.",
        "target_positions": 14,
        "min_positions": 10,
        "max_positions": 18,
        "max_sector_pct": 20.0,
        "max_single_pct": 6.0,
        "min_cash_pct": 30.0,
        "max_risk_per_trade_pct": 1.0,
        "stop_loss_r": -0.85,
        "take_profit_r": 1.75,
        "min_consensus_hold": 0.30,
        "min_consensus_buy": 0.58,
        "catalyst_guard_days": 14,
        "instrument_pref": "defined_risk_only",
        "cadence": "biweekly",
        "target_net_min": -10.0,
        "target_net_max": 35.0,
        "max_new_trades_per_week": 2,
    },
}

_ALL_GICS_SECTORS = [
    "Information Technology",
    "Healthcare",
    "Financials",
    "Industrials",
    "Consumer Discretionary",
    "Communication Services",
    "Consumer Staples",
    "Energy",
    "Materials",
    "Utilities",
    "Real Estate",
]


def resolve_portfolio_prefs(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merges user overrides onto the chosen preset with safe bounds."""
    data = dict(raw or {})
    preset_key = str(data.get("preset") or "capital_preservation_alpha")
    if preset_key not in PORTFOLIO_PRESETS:
        preset_key = "capital_preservation_alpha"
    merged = dict(PORTFOLIO_PRESETS[preset_key])

    def _clamp(val: Any, lo: float, hi: float, fallback: float) -> float:
        try:
            v = float(val)
        except (TypeError, ValueError):
            return fallback
        return max(lo, min(hi, v))

    def _clamp_int(val: Any, lo: int, hi: int, fallback: int) -> int:
        try:
            v = int(round(float(val)))
        except (TypeError, ValueError):
            return fallback
        return max(lo, min(hi, v))

    if "target_positions" in data:
        tp = _clamp_int(data["target_positions"], 5, 30, merged["target_positions"])
        merged["target_positions"] = tp
        merged["min_positions"] = max(4, tp - 3)
        merged["max_positions"] = min(35, tp + 3)
    if "max_sector_pct" in data:
        merged["max_sector_pct"] = _clamp(data["max_sector_pct"], 10.0, 60.0, merged["max_sector_pct"])
    if "max_single_pct" in data:
        merged["max_single_pct"] = _clamp(data["max_single_pct"], 2.0, 25.0, merged["max_single_pct"])
    if "min_cash_pct" in data:
        merged["min_cash_pct"] = _clamp(data["min_cash_pct"], 0.0, 60.0, merged["min_cash_pct"])
    if "max_risk_per_trade_pct" in data:
        merged["max_risk_per_trade_pct"] = _clamp(data["max_risk_per_trade_pct"], 0.25, 5.0, merged["max_risk_per_trade_pct"])
    if "catalyst_guard_days" in data:
        merged["catalyst_guard_days"] = _clamp_int(data["catalyst_guard_days"], 0, 30, merged["catalyst_guard_days"])
    if "min_consensus_buy" in data:
        merged["min_consensus_buy"] = round(_clamp(data["min_consensus_buy"], 0.30, 0.85, merged["min_consensus_buy"]), 2)
    if data.get("instrument_pref") in ("balanced_defined_risk", "defined_risk_only", "equities_only"):
        merged["instrument_pref"] = data["instrument_pref"]
    if data.get("cadence") in ("daily_active", "weekly", "biweekly"):
        merged["cadence"] = data["cadence"]
    if "nav_usd" in data:
        merged["nav_usd"] = _clamp(data["nav_usd"], 5_000.0, 50_000_000.0, DEFAULT_NAV_USD)
    else:
        merged.setdefault("nav_usd", DEFAULT_NAV_USD)
    if "auto_execute_enabled" in data:
        merged["auto_execute_enabled"] = bool(data["auto_execute_enabled"])
    else:
        merged.setdefault("auto_execute_enabled", True)
    return merged


def load_user_portfolio_prefs(admin_db: Database, user_id: UUID) -> dict[str, Any]:
    with admin_db.connection() as conn:
        row = conn.execute(
            "SELECT portfolio_prefs, max_risk_per_trade_pct::float8 AS max_risk FROM user_profiles WHERE user_id = %s",
            (user_id,),
        ).fetchone()
    raw = dict(row["portfolio_prefs"] or {}) if row and row.get("portfolio_prefs") else {}
    if row and row.get("max_risk") is not None and "max_risk_per_trade_pct" not in raw:
        raw["max_risk_per_trade_pct"] = float(row["max_risk"])
    return resolve_portfolio_prefs(raw)


def save_user_portfolio_prefs(admin_db: Database, user_id: UUID, updates: dict[str, Any]) -> dict[str, Any]:
    current = load_user_portfolio_prefs(admin_db, user_id)
    # If switching preset cleanly without explicit numeric overrides, reset to preset defaults
    if updates.get("preset") and updates.get("preset") != current.get("preset") and len(updates) == 1:
        merged = resolve_portfolio_prefs({"preset": updates["preset"], "nav_usd": current.get("nav_usd", DEFAULT_NAV_USD)})
    else:
        combined = {**current, **updates}
        merged = resolve_portfolio_prefs(combined)
    with admin_db.connection() as conn:
        conn.execute(
            """
            UPDATE user_profiles
            SET portfolio_prefs = %s::jsonb,
                max_risk_per_trade_pct = %s,
                updated_at = now()
            WHERE user_id = %s
            """,
            (json.dumps(merged), merged["max_risk_per_trade_pct"], user_id),
        )
        conn.commit()
    return merged


def _days_until(dt_val: Any, today: date) -> int | None:
    if not dt_val:
        return None
    if isinstance(dt_val, datetime):
        d = dt_val.date()
    elif isinstance(dt_val, date):
        d = dt_val
    else:
        try:
            d = date.fromisoformat(str(dt_val)[:10])
        except ValueError:
            return None
    return (d - today).days


def _min_leg_dte(structure_spec: dict[str, Any] | None, today: date) -> int | None:
    if not isinstance(structure_spec, dict):
        return None
    legs = structure_spec.get("legs") or []
    dtes = []
    for leg in legs:
        d = _days_until(leg.get("expiry"), today)
        if d is not None:
            dtes.append(d)
    return min(dtes) if dtes else None


def _is_defined_risk(structure_kind: str) -> bool:
    return structure_kind in ("call_spread", "put_spread", "collar", "iron_condor", "calendar_spread", "long_call", "long_put")


def evaluate_holdings_actions(
    open_trades: list[dict[str, Any]],
    live_signals: dict[int, dict[str, Any]],
    next_events: dict[int, dict[str, Any]],
    vol_map: dict[int, dict[str, Any]],
    prefs: dict[str, Any],
    *,
    today: date | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Evaluates every open position and classifies into Sell/Trim/Hedge actions vs. Hold Strong.

    Returns (actions, holds, book_metrics).
    """
    ref_day = today or datetime.now(timezone.utc).date()
    n_open = len(open_trades)
    nav = float(prefs.get("nav_usd") or DEFAULT_NAV_USD)

    # Compute effective share of invested book per position.
    # If all trades use a small risk-budget weight (e.g. 1.5%), normalize by sum(wt)
    # so sector concentration reflects true exposure within the active book.
    raw_weights = [max(0.5, float(t.get("pct_portfolio_wt") or 1.0)) for t in open_trades]
    total_raw_wt = sum(raw_weights) or 1.0

    sector_buckets: dict[str, list[dict[str, Any]]] = {}
    sector_share: dict[str, float] = {}
    long_share = 0.0
    short_share = 0.0
    defined_risk_count = 0
    total_book_wt_pct = 0.0

    enriched_open: list[dict[str, Any]] = []
    for idx, t in enumerate(open_trades):
        cid = int(t["company_id"])
        book_share_pct = round(100.0 * raw_weights[idx] / total_raw_wt, 1)
        wt_pct = float(t.get("pct_portfolio_wt") or 0.0)
        total_book_wt_pct += wt_pct
        sec = t.get("sector") or "Other"
        sector_share[sec] = round(sector_share.get(sec, 0.0) + book_share_pct, 1)

        is_bear = t.get("direction") == "bearish" or t.get("structure_kind") in ("put_spread", "equity_short", "long_put")
        if is_bear:
            short_share += book_share_pct
        else:
            long_share += book_share_pct
        if _is_defined_risk(str(t.get("structure_kind") or "")):
            defined_risk_count += 1

        sig = live_signals.get(cid) or {}
        ev = next_events.get(cid) or {}
        vol = vol_map.get(cid) or {}

        cur_score = sig.get("consensus_score")
        cur_score_f = float(cur_score) if cur_score is not None else None
        signed_alignment = None
        if cur_score_f is not None:
            signed_alignment = (-cur_score_f) if is_bear else cur_score_f

        ev_days = _days_until(ev.get("event_date"), ref_day)
        dte = _min_leg_dte(t.get("structure_spec"), ref_day)

        item = {
            **t,
            "sector": sec,
            "is_bear": is_bear,
            "is_defined_risk": _is_defined_risk(str(t.get("structure_kind") or "")),
            "book_share_pct": book_share_pct,
            "cur_consensus": round(cur_score_f, 3) if cur_score_f is not None else None,
            "signed_alignment": round(signed_alignment, 3) if signed_alignment is not None else None,
            "desks_reporting": sig.get("desks_reporting"),
            "agreement_ratio": sig.get("agreement_ratio"),
            "next_event_date": str(ev["event_date"]) if ev.get("event_date") else None,
            "next_event_type": ev.get("event_type"),
            "next_event_title": ev.get("title"),
            "next_event_days": ev_days,
            "min_leg_dte": dte,
            "iv30_pct": vol.get("iv30_pct"),
            "iv_rank_52w": vol.get("iv_rank_52w"),
            "bear_critic_summary": sig.get("bear_critic_summary"),
            "lead_summary": sig.get("lead_summary"),
        }
        # Retain quality score (higher = stronger candidate to keep if a sector must be trimmed)
        retain = 50.0
        if signed_alignment is not None:
            retain += signed_alignment * 45.0
        if item["is_defined_risk"]:
            retain += 6.0
        if item.get("live_r") is not None:
            retain += max(-15.0, min(15.0, float(item["live_r"]) * 6.0))
        if ev_days is not None and 0 <= ev_days <= int(prefs["catalyst_guard_days"]) and not item["is_defined_risk"]:
            retain -= 10.0
        item["retain_score"] = round(retain, 1)

        enriched_open.append(item)
        sector_buckets.setdefault(sec, []).append(item)

    # Identify excess holdings in any overweight sector (> max_sector_pct)
    max_sec = float(prefs["max_sector_pct"])
    sector_trim_ids: dict[str, dict[str, Any]] = {}
    overweight_sectors: list[dict[str, Any]] = []
    if n_open >= 4:
        for sec, items in sector_buckets.items():
            share = sector_share.get(sec, 0.0)
            if share > max_sec + 0.5 and len(items) > 1:
                overweight_sectors.append({"sector": sec, "share_pct": share, "cap_pct": max_sec, "count": len(items)})
                # Sort weakest retain_score first; mark enough to restore <= max_sector_pct
                ranked_weakest = sorted(items, key=lambda x: (x["retain_score"], x.get("signed_alignment") or 0.0))
                leaders = [x["ticker"] for x in ranked_weakest[-2:]][::-1]
                running = share
                for cand in ranked_weakest:
                    if running <= max_sec + 1.0:
                        break
                    # Never trim every name in the sector; keep at least 1 leader
                    if len(items) - len([k for k in sector_trim_ids if sector_trim_ids[k]["sector"] == sec]) <= 1:
                        break
                    sector_trim_ids[str(cand["id"])] = {
                        "sector": sec,
                        "sector_share": share,
                        "cap_pct": max_sec,
                        "keep_leaders": [tkr for tkr in leaders if tkr != cand["ticker"]][:2],
                    }
                    running -= cand["book_share_pct"]

    actions: list[dict[str, Any]] = []
    holds: list[dict[str, Any]] = []

    stop_r = float(prefs["stop_loss_r"])
    tp_r = float(prefs["take_profit_r"])
    min_hold = float(prefs["min_consensus_hold"])
    cat_days = int(prefs["catalyst_guard_days"])

    for item in enriched_open:
        live_r = float(item.get("live_r") or 0.0)
        live_pct = float(item.get("live_pct") or 0.0)
        align = item.get("signed_alignment")
        ev_days = item.get("next_event_days")
        dte = item.get("min_leg_dte")

        reasons: list[str] = []
        action_type: str | None = None
        urgency = "low"
        urgency_rank = 9

        # 1. Hard thesis flip / collapse
        if align is not None and align <= -0.15:
            action_type = "SELL · THESIS FLIP"
            urgency = "urgent"
            urgency_rank = 1
            reasons.append(
                f"Live desk consensus flipped against your {'bearish' if item['is_bear'] else 'bullish'} position "
                f"(current {item['cur_consensus']:+.2f}). Capital preservation rule: exit invalidated theses immediately."
            )
        elif align is not None and align < min_hold:
            action_type = "SELL · THESIS DECAY"
            urgency = "high"
            urgency_rank = 3
            reasons.append(
                f"Desk conviction decayed to {item['cur_consensus']:+.2f} (below your {min_hold:.2f} hold floor). "
                f"Rotate capital into higher-conviction ideas."
            )

        # 2. Stop-loss / risk breach (options guarded against phantom zero-bid OPRA quotes)
        opt_info = item.get("options") if isinstance(item.get("options"), dict) else None
        has_live_opra_legs = bool(opt_info and opt_info.get("has_legs") and opt_info.get("live_quotes_matched", 0) >= opt_info.get("legs_count", 1))
        has_two_sided_quotes = bool(
            has_live_opra_legs
            and all((l.get("live_bid") is not None and float(l["live_bid"]) > 0) for l in (opt_info.get("legs") or []))
        )
        if item["is_defined_risk"] and opt_info and opt_info.get("has_legs"):
            # Require live two-sided OPRA quotes before firing a hard -50% option debit stop
            stop_hit = has_two_sided_quotes and (live_pct <= -50.0 or live_r <= stop_r)
        else:
            stop_hit = (live_r <= stop_r) or (not item["is_defined_risk"] and live_pct <= -8.0) or (item["is_defined_risk"] and live_pct <= -50.0)
        if stop_hit:
            if urgency_rank > 2:
                action_type = "SELL · STOP HIT"
                urgency = "urgent"
                urgency_rank = 2
            stop_src = "live OPRA spread mark" if has_two_sided_quotes else "market mark"
            reasons.append(
                f"Down {live_pct:+.1f}% ({live_r:+.2f}R on {stop_src}), breaching your capital-preservation stop. Cut losers fast."
            )

        # 3. Take-profit: options 60% of max profit cap OR +2R equity/spread winner
        opt_pct_max = float(opt_info["pct_of_max_profit"]) if (has_live_opra_legs and opt_info.get("pct_of_max_profit") is not None) else None
        if opt_pct_max is not None and opt_pct_max >= 60.0 and has_two_sided_quotes:
            if urgency_rank > 3:
                action_type = "TAKE PROFIT · 60% MAX"
                urgency = "high"
                urgency_rank = 3
            reasons.append(
                f"Spread captured {opt_pct_max:.0f}% of its capped max profit ({live_pct:+.1f}% / {live_r:+.2f}R on live OPRA). Bank gains before theta/reversal risk erodes remaining upside."
            )
        elif live_r >= tp_r or (not item["is_defined_risk"] and live_pct >= 18.0):
            if urgency_rank > 4:
                action_type = "TRIM 50% · LOCK +2R"
                urgency = "high"
                urgency_rank = 4
            reasons.append(
                f"Up {live_pct:+.1f}% ({live_r:+.2f}R) — hit your +{tp_r:.1f}R target. Trim 50% to bank gains and trail stop to breakeven."
            )

        # 4. Sector concentration trim
        sec_trim = sector_trim_ids.get(str(item["id"]))
        if sec_trim:
            if urgency_rank > 5:
                action_type = "TRIM / ROTATE · SECTOR CAP"
                urgency = "high"
                urgency_rank = 5
            keep_str = ", ".join(sec_trim["keep_leaders"]) if sec_trim["keep_leaders"] else "top sector leaders"
            reasons.append(
                f"{sec_trim['sector']} is {sec_trim['sector_share']:.0f}% of your book (above your {sec_trim['cap_pct']:.0f}% cap). "
                f"Weakest retain score ({item['retain_score']:.0f}/100) in the sector — rotate out while keeping {keep_str}."
            )

        # 5. Unhedged binary event risk inside catalyst guard
        if ev_days is not None and 0 <= ev_days <= cat_days and not item["is_defined_risk"]:
            if urgency_rank > 6:
                action_type = "HEDGE · EVENT RISK"
                urgency = "medium"
                urgency_rank = 6
            reasons.append(
                f"{item.get('next_event_type') or 'Binary catalyst'} in {ev_days}d ({item['next_event_date']}) on an unhedged equity. "
                f"Convert to a defined-risk spread or collar to cap gap risk."
            )

        # 6. Options DTE expiry management
        if dte is not None and dte <= 10:
            if urgency_rank > 6:
                action_type = "ROLL / CLOSE · DTE"
                urgency = "medium"
                urgency_rank = 6
            reasons.append(f"Option leg expires in {dte} days — avoid late gamma/pin risk by closing or rolling out 30-45D.")

        if action_type:
            actions.append(
                {
                    "trade_id": str(item["id"]),
                    "company_id": item["company_id"],
                    "ticker": item["ticker"],
                    "name": item.get("name") or item["ticker"],
                    "sector": item["sector"],
                    "structure_kind": item["structure_kind"],
                    "direction": item["direction"],
                    "action": action_type,
                    "urgency": urgency,
                    "urgency_rank": urgency_rank,
                    "entry_px": item.get("entry_px"),
                    "mark_px": item.get("mark_px"),
                    "live_pct": round(live_pct, 2),
                    "live_r": round(live_r, 2),
                    "book_share_pct": item["book_share_pct"],
                    "cur_consensus": item["cur_consensus"],
                    "retain_score": item["retain_score"],
                    "next_event_date": item["next_event_date"],
                    "next_event_days": ev_days,
                    "reason": " ".join(reasons),
                    "reasons": reasons,
                }
            )
        else:
            holds.append(
                {
                    "trade_id": str(item["id"]),
                    "ticker": item["ticker"],
                    "name": item.get("name") or item["ticker"],
                    "sector": item["sector"],
                    "structure_kind": item["structure_kind"],
                    "direction": item["direction"],
                    "live_pct": round(live_pct, 2),
                    "live_r": round(live_r, 2),
                    "cur_consensus": item["cur_consensus"],
                    "retain_score": item["retain_score"],
                    "book_share_pct": item["book_share_pct"],
                    "status_note": (
                        f"Aligned ({item['cur_consensus']:+.2f})"
                        if item["cur_consensus"] is not None
                        else "Thesis intact"
                    ),
                }
            )

    actions.sort(key=lambda x: (x["urgency_rank"], x["retain_score"]))
    holds.sort(key=lambda x: -(x["retain_score"] or 0.0))

    # Sector breakdown sorted descending
    sector_breakdown = [
        {
            "sector": sec,
            "count": len(sector_buckets[sec]),
            "share_pct": round(sector_share[sec], 1),
            "over_cap": sector_share[sec] > max_sec + 0.5,
            "tickers": [x["ticker"] for x in sector_buckets[sec]],
        }
        for sec in sorted(sector_share.keys(), key=lambda s: -sector_share[s])
    ]

    net_exposure_pct = round(long_share - short_share, 1) if n_open else 0.0
    defined_risk_pct = round(100.0 * defined_risk_count / n_open, 1) if n_open else 0.0

    # Portfolio Health Score (0-100)
    score = 100
    health_drivers: list[dict[str, Any]] = []

    if n_open == 0:
        score = 78
        health_drivers.append({"label": "100% Cash (Ready to Deploy)", "delta": -22, "tone": "warn", "detail": f"0 of {prefs['target_positions']} target slots filled. Deploy gradually (2-3 positions/week)."})
    else:
        for ow in overweight_sectors:
            excess = ow["share_pct"] - ow["cap_pct"]
            pen = min(25, max(6, int(round(excess * 1.1))))
            score -= pen
            health_drivers.append({
                "label": f"{ow['sector']} Crowding ({ow['share_pct']:.0f}% vs {ow['cap_pct']:.0f}% cap)",
                "delta": -pen,
                "tone": "bear",
                "detail": f"{ow['count']} of {n_open} holdings in {ow['sector']}. Rotate weakest names into underrepresented sectors.",
            })

        urgent_exits = [a for a in actions if a["urgency"] == "urgent"]
        if urgent_exits:
            pen = min(25, len(urgent_exits) * 10)
            score -= pen
            health_drivers.append({
                "label": f"{len(urgent_exits)} Urgent Exit(s) (Stop / Thesis Flip)",
                "delta": -pen,
                "tone": "bear",
                "detail": ", ".join(a["ticker"] for a in urgent_exits),
            })

        event_flags = [a for a in actions if "EVENT RISK" in a["action"]]
        if event_flags:
            pen = min(15, len(event_flags) * 5)
            score -= pen
            health_drivers.append({
                "label": f"{len(event_flags)} Unhedged Catalyst Risk(s)",
                "delta": -pen,
                "tone": "warn",
                "detail": ", ".join(a["ticker"] for a in event_flags),
            })

        if n_open < int(prefs["min_positions"]):
            pen = min(14, (int(prefs["min_positions"]) - n_open) * 2)
            score -= pen
            health_drivers.append({
                "label": f"Under-Diversified ({n_open} vs {prefs['min_positions']}-{prefs['max_positions']} target)",
                "delta": -pen,
                "tone": "warn",
                "detail": "Add uncorrelated sectors gradually to reduce single-stock variance.",
            })
        elif n_open > int(prefs["max_positions"]):
            pen = min(12, (n_open - int(prefs["max_positions"])) * 2)
            score -= pen
            health_drivers.append({
                "label": f"Over-Extended ({n_open} vs {prefs['max_positions']} max)",
                "delta": -pen,
                "tone": "warn",
                "detail": "Consolidate into your highest-conviction setups to avoid index dilution.",
            })

        if net_exposure_pct > float(prefs["target_net_max"]) + 10.0:
            score -= 8
            health_drivers.append({
                "label": f"High Net Long Skew ({net_exposure_pct:+.0f}%)",
                "delta": -8,
                "tone": "warn",
                "detail": f"Target band is {prefs['target_net_min']:+.0f}% to {prefs['target_net_max']:+.0f}%. Add defined-risk put spreads for downside ballast.",
            })
        elif defined_risk_pct >= 25.0:
            health_drivers.append({
                "label": f"Defined-Risk Protection ({defined_risk_pct:.0f}% of book)",
                "delta": 0,
                "tone": "bull",
                "detail": "Options spreads cap max loss cleanly in line with capital preservation.",
            })

        if not health_drivers:
            health_drivers.append({
                "label": "Well-Balanced Portfolio",
                "delta": 0,
                "tone": "bull",
                "detail": "Sector caps, thesis alignment, stops, and directional balance all pass your rules.",
            })

    score = max(15, min(100, score))
    grade = "A" if score >= 85 else ("B" if score >= 72 else ("C" if score >= 58 else "D"))

    # Note: user_trades often stores 1.5% risk budget as pct_portfolio_wt; show both risk budget sum and notional estimate
    est_cash_pct = max(0.0, round(100.0 - total_book_wt_pct, 1))
    missing_sectors = [s for s in _ALL_GICS_SECTORS if s not in sector_share]

    metrics = {
        "nav_usd": nav,
        "open_count": n_open,
        "target_positions": int(prefs["target_positions"]),
        "min_positions": int(prefs["min_positions"]),
        "max_positions": int(prefs["max_positions"]),
        "slots_remaining": max(0, int(prefs["target_positions"]) - n_open),
        "long_count": sum(1 for x in enriched_open if not x["is_bear"]),
        "short_count": sum(1 for x in enriched_open if x["is_bear"]),
        "long_share_pct": round(long_share, 1),
        "short_share_pct": round(short_share, 1),
        "net_exposure_pct": net_exposure_pct,
        "defined_risk_pct": defined_risk_pct,
        "booked_weight_sum_pct": round(total_book_wt_pct, 1),
        "est_cash_pct": est_cash_pct,
        "health_score": score,
        "health_grade": grade,
        "health_drivers": health_drivers,
        "sector_breakdown": sector_breakdown,
        "overweight_sectors": overweight_sectors,
        "missing_sectors": missing_sectors,
    }
    return actions, holds, metrics


def rank_buy_recommendations(
    candidates: list[dict[str, Any]],
    held_tickers: set[str],
    book_metrics: dict[str, Any],
    sell_actions: list[dict[str, Any]],
    prefs: dict[str, Any],
    *,
    today: date | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Ranks top new trade ideas factoring in current holdings, sector caps, and capital preservation."""
    ref_day = today or datetime.now(timezone.utc).date()
    max_sec = float(prefs["max_sector_pct"])
    min_buy = float(prefs["min_consensus_buy"])
    cat_days = int(prefs["catalyst_guard_days"])
    nav = float(prefs.get("nav_usd") or DEFAULT_NAV_USD)
    risk_pct = float(prefs["max_risk_per_trade_pct"])
    max_single = float(prefs["max_single_pct"])
    inst_pref = str(prefs.get("instrument_pref") or "balanced_defined_risk")

    sector_share_map = {s["sector"]: float(s["share_pct"]) for s in book_metrics.get("sector_breakdown") or []}
    net_exp = float(book_metrics.get("net_exposure_pct") or 0.0)
    target_net_max = float(prefs.get("target_net_max") or 55.0)
    target_net_min = float(prefs.get("target_net_min") or 15.0)
    need_hedges = net_exp > target_net_max
    need_longs = net_exp < target_net_min or book_metrics.get("open_count", 0) < 4

    # Candidates to swap out of if book is crowded or overweight
    trim_candidates = [a for a in sell_actions if "TRIM" in a["action"] or "SELL" in a["action"]]

    scored: list[dict[str, Any]] = []
    for c in candidates:
        tkr = str(c.get("ticker") or "").upper()
        if not tkr or tkr in held_tickers:
            continue
        score_raw = c.get("consensus_score")
        if score_raw is None:
            continue
        cs = float(score_raw)
        abs_cs = abs(cs)
        if abs_cs < min_buy:
            continue

        direction = "bullish" if cs > 0 else "bearish"
        sec = c.get("sector") or "Other"
        cur_sec_share = sector_share_map.get(sec, 0.0)

        # Hard skip overweight sectors when we already have an established book!
        if cur_sec_share >= max_sec - 0.5 and book_metrics.get("open_count", 0) >= 4:
            continue

        desks = int(c.get("desks_reporting") or 0)
        agree = float(c.get("agreement_ratio") or 0.0)
        spot = float(c.get("spot_px") or 0.0)
        if spot <= 0:
            continue

        iv30 = c.get("iv30_pct")
        ivr = c.get("iv_rank_52w")
        ev_days = _days_until(c.get("next_event_date"), ref_day)
        near_event = ev_days is not None and 0 <= ev_days <= cat_days
        has_bc = bool(c.get("bear_critic_thesis"))
        pending_app = c.get("pending_proposal") if isinstance(c.get("pending_proposal"), dict) else None
        pending_app_id = c.get("pending_approval_id")

        # Choose capital-preserving structure
        if pending_app and pending_app.get("structure_kind"):
            rec_struct = str(pending_app["structure_kind"])
            if direction == "bearish" and rec_struct == "equity_short" and inst_pref != "equities_only":
                rec_struct = "put_spread"
        elif direction == "bearish":
            # Never naked short for capital preservation unless equities_only
            rec_struct = "equity_short" if inst_pref == "equities_only" else "put_spread"
        else:
            if inst_pref == "defined_risk_only":
                rec_struct = "call_spread"
            elif inst_pref == "equities_only":
                rec_struct = "equity_long"
            else:
                # Prefer defined-risk call spread when near binary event or elevated volatility (IV30 >= 48%)
                if near_event or (iv30 is not None and float(iv30) >= 48.0):
                    rec_struct = "call_spread"
                else:
                    rec_struct = "equity_long"

        # Compute Portfolio Fit Score (0-100)
        fit = 0.0
        # 1. Signal Quality (0-40)
        fit += min(28.0, abs_cs * 38.0)
        fit += min(7.0, desks * 0.7)
        fit += min(5.0, agree * 5.0)
        if has_bc:
            fit += 2.0

        # 2. Diversification & Sector Fit (0-30)
        if cur_sec_share == 0.0:
            fit += 30.0
            sec_tag = "NEW SECTOR"
            sec_why = f"Adds {sec} (0% of book today)"
        elif cur_sec_share < 12.0:
            fit += 20.0
            sec_tag = "UNDERWEIGHT"
            sec_why = f"Builds underweight {sec} ({cur_sec_share:.0f}% vs {max_sec:.0f}% cap)"
        else:
            fit += 10.0
            sec_tag = "ROOM IN CAP"
            sec_why = f"Fits inside {sec} cap ({cur_sec_share:.0f}% / {max_sec:.0f}%)"

        # 3. Directional Balance Fit (0-15)
        if direction == "bearish" and need_hedges:
            fit += 15.0
            bal_why = "provides defined-risk downside ballast"
        elif direction == "bullish" and need_longs:
            fit += 14.0
            bal_why = "builds core upside exposure"
        elif direction == "bearish":
            fit += 10.0
            bal_why = "adds asymmetric portfolio hedge"
        else:
            fit += 11.0
            bal_why = "adds diversifying alpha"

        # 4. Capital Preservation & Catalyst Fit (0-15)
        is_spread = _is_defined_risk(rec_struct)
        if not near_event:
            fit += 8.0
        elif is_spread:
            fit += 4.0  # Spread caps gap risk even near catalyst
        else:
            fit -= 6.0

        if is_spread:
            fit += 5.0
        elif iv30 is not None and float(iv30) <= 35.0:
            fit += 6.0  # Low-vol quality compounder

        rr_val = None
        if pending_app and pending_app.get("est_max_loss_usd") and pending_app.get("est_max_gain_usd"):
            ml = float(pending_app["est_max_loss_usd"])
            mg = float(pending_app["est_max_gain_usd"])
            if ml > 0:
                rr_val = round(mg / ml, 2)
                if rr_val >= 2.0:
                    fit += 5.0

        fit_score = max(1, min(99, int(round(fit))))

        # Compute Capital-Preserving Position Sizing
        max_risk_usd = round(nav * (risk_pct / 100.0), 0)
        if is_spread:
            # For defined-risk spreads, debit = max loss (1R)
            alloc_usd = max_risk_usd
            alloc_pct = round(risk_pct, 2)
            stop_note = "Max loss capped at spread debit (defined risk)"
        else:
            # For equities: -7% stop -> notional = risk / 0.07, capped at max_single_pct
            stop_pct = 7.0
            raw_alloc_pct = min(max_single, risk_pct / (stop_pct / 100.0))
            alloc_pct = round(raw_alloc_pct, 1)
            alloc_usd = round(nav * (alloc_pct / 100.0), 0)
            stop_px = round(spot * (1.0 - stop_pct / 100.0) if direction == "bullish" else spot * (1.0 + stop_pct / 100.0), 2)
            tgt_px = round(spot * (1.0 + (stop_pct * 2.15) / 100.0) if direction == "bullish" else spot * (1.0 - (stop_pct * 2.15) / 100.0), 2)
            stop_note = f"Stop ${stop_px:.2f} (-{stop_pct:.0f}% / -1R) · Target ${tgt_px:.2f} (+2.1R)"

        why_fits = f"{sec_why}; {bal_why}."
        if near_event:
            why_fits += f" Event in {ev_days}d — use defined-risk spread."

        scored.append(
            {
                "company_id": int(c["company_id"]),
                "ticker": tkr,
                "name": c.get("name") or tkr,
                "sector": sec,
                "sector_tag": sec_tag,
                "direction": direction,
                "consensus_score": round(cs, 3),
                "desks_reporting": desks,
                "agreement_ratio": round(agree, 2),
                "spot_px": round(spot, 2),
                "recommended_structure": rec_struct,
                "is_defined_risk": is_spread,
                "fit_score": fit_score,
                "suggested_alloc_usd": alloc_usd,
                "suggested_alloc_pct": alloc_pct,
                "max_risk_usd": max_risk_usd,
                "stop_note": stop_note,
                "rr_ratio": rr_val,
                "iv30_pct": float(iv30) if iv30 is not None else None,
                "iv_rank_52w": float(ivr) if ivr is not None else None,
                "next_event_date": str(c["next_event_date"]) if c.get("next_event_date") else None,
                "next_event_type": c.get("next_event_type"),
                "next_event_days": ev_days,
                "near_event": near_event,
                "why_fits": why_fits,
                "lead_thesis": str(c.get("lead_thesis") or "")[:180],
                "bear_critic_thesis": str(c.get("bear_critic_thesis") or "")[:160],
                "pending_approval_id": pending_app_id,
                "pending_proposal": pending_app,
            }
        )

    scored.sort(key=lambda x: (-x["fit_score"], -abs(x["consensus_score"])))

    # Enforce sector diversification (max 2 per sector) AND directional balance
    # so a balanced book sees both diversifying bullish longs and defined-risk hedges.
    picked: list[dict[str, Any]] = []
    sec_counts: dict[str, int] = {}
    dir_counts: dict[str, int] = {"bullish": 0, "bearish": 0}
    max_per_dir = (
        limit
        if need_hedges or need_longs
        else max(4, (limit + 1) // 2)
    )
    for row in scored:
        s = row["sector"]
        d = row["direction"]
        if sec_counts.get(s, 0) >= 2:
            continue
        if dir_counts.get(d, 0) >= max_per_dir:
            continue
        sec_counts[s] = sec_counts.get(s, 0) + 1
        dir_counts[d] = dir_counts.get(d, 0) + 1
        # Attach a swap pairing if book has overweight trims or is near target slots
        if trim_candidates and (book_metrics.get("slots_remaining", 0) <= 3 or book_metrics.get("overweight_sectors")):
            swap_src = trim_candidates[(len(picked)) % len(trim_candidates)]
            row["swap_suggestion"] = f"Rotate out of {swap_src['ticker']} ({swap_src['sector']}) → into {row['ticker']} ({row['sector']})"
        else:
            row["swap_suggestion"] = None
        picked.append(row)
        if len(picked) >= limit:
            break

    # If one direction didn't have enough candidates to fill `limit`, backfill cleanly
    if len(picked) < limit:
        picked_tkrs = {p["ticker"] for p in picked}
        for row in scored:
            if row["ticker"] in picked_tkrs:
                continue
            s = row["sector"]
            if sec_counts.get(s, 0) >= 2:
                continue
            sec_counts[s] = sec_counts.get(s, 0) + 1
            if trim_candidates and (book_metrics.get("slots_remaining", 0) <= 3 or book_metrics.get("overweight_sectors")):
                swap_src = trim_candidates[(len(picked)) % len(trim_candidates)]
                row["swap_suggestion"] = f"Rotate out of {swap_src['ticker']} ({swap_src['sector']}) → into {row['ticker']} ({row['sector']})"
            else:
                row["swap_suggestion"] = None
            picked.append(row)
            picked_tkrs.add(row["ticker"])
            if len(picked) >= limit:
                break

    return picked


def build_cadence_playbook(prefs: dict[str, Any], metrics: dict[str, Any], sell_count: int) -> dict[str, Any]:
    """Generates a tailored cadence, sizing & risk-management playbook for the user's current book."""
    cadence_key = str(prefs.get("cadence") or "weekly")
    cadence_map = {
        "daily_active": ("Daily (10 min at 9:45 AM & 3:30 PM ET)", "Active tactical rotation; up to 4-5 trades/week."),
        "weekly": ("Weekly Rebalance (Sun/Mon) + Daily 5-min Risk Check", f"Act on urgent stops/thesis flips daily; add max {prefs['max_new_trades_per_week']} new names/week."),
        "biweekly": ("Bi-Weekly Rebalance + Daily Stop Check", "Low-turnover compounding; max 2 new entries/week."),
    }
    cadence_title, cadence_desc = cadence_map.get(cadence_key, cadence_map["weekly"])
    nav = float(prefs.get("nav_usd") or DEFAULT_NAV_USD)
    risk_usd = round(nav * float(prefs["max_risk_per_trade_pct"]) / 100.0)
    core_eq_usd = round(nav * min(float(prefs["max_single_pct"]), float(prefs["max_risk_per_trade_pct"]) / 0.07))

    next_action_headline = (
        f"Prioritize {sell_count} trim/exit action(s) first to restore your {prefs['max_sector_pct']:.0f}% sector cap, then rotate into 1-2 new sectors."
        if sell_count > 0
        else f"Book is clean ({metrics['open_count']}/{prefs['target_positions']} slots). Add {min(int(prefs['max_new_trades_per_week']), max(1, metrics['slots_remaining']))} diversifying position(s) this week."
    )

    return {
        "cadence_title": cadence_title,
        "cadence_desc": cadence_desc,
        "next_action_headline": next_action_headline,
        "rules": [
            {
                "title": "Position Count Sweet Spot",
                "value": f"{prefs['min_positions']}–{prefs['max_positions']} names (Target {prefs['target_positions']})",
                "why": "Captures ~90% of single-stock diversification without diluting your top-decile desk alpha into an index closet.",
            },
            {
                "title": "Trade Cadence & Turnover",
                "value": f"Max {prefs['max_new_trades_per_week']} new/wk · Daily stop check",
                "why": "Check Sells/Stops daily (5 min), but batch new buys weekly so thesis catalysts play out without overtrading.",
            },
            {
                "title": "Capital-Preserving Sizing",
                "value": f"{prefs['max_risk_per_trade_pct']:.2f}% risk (~${risk_usd:,.0f}) per trade",
                "why": f"Core equity w/ -7% stop ≈ ${core_eq_usd:,.0f} ({round(100*core_eq_usd/nav,1)}%); defined-risk spread debit ≈ ${risk_usd:,.0f}. Even 8 straight stops = -10% max drawdown.",
            },
            {
                "title": "Sector & Cash Guardrails",
                "value": f"≤{prefs['max_sector_pct']:.0f}% sector · ≥{prefs['min_cash_pct']:.0f}% cash",
                "why": "Hard sector caps prevent correlated drawdowns (e.g., an AI/semi pullback), while 20% cash funds dislocations.",
            },
            {
                "title": "Asymmetric Exit Discipline",
                "value": f"Cut {prefs['stop_loss_r']:+.1f}R · Trim 50% at +{prefs['take_profit_r']:.1f}R",
                "why": "Exit losers mechanically on stop or thesis flip; bank half at +2R and trail to breakeven so winners compound risk-free.",
            },
        ],
    }


def build_portfolio_advisor(
    admin_db: Database,
    app_db: Database,
    *,
    user_id: UUID,
    nav_override_usd: float | None = None,
) -> dict[str, Any]:
    """Full end-to-end Portfolio Co-Pilot payload for My Book."""
    prefs = load_user_portfolio_prefs(admin_db, user_id)
    if nav_override_usd and nav_override_usd > 0:
        prefs["nav_usd"] = round(float(nav_override_usd), 2)

    paper_book = fetch_user_paper_book(admin_db, app_db, user_id)
    open_trades = [t for t in (paper_book.get("trades") or []) if t.get("status") == "open"]
    held_cids = list({int(t["company_id"]) for t in open_trades})
    held_tickers = {str(t["ticker"]).upper() for t in open_trades}

    live_signals: dict[int, dict[str, Any]] = {}
    next_events: dict[int, dict[str, Any]] = {}
    vol_map: dict[int, dict[str, Any]] = {}

    with admin_db.connection() as conn:
        if held_cids:
            sig_rows = conn.execute(
                """
                SELECT s.company_id,
                       s.consensus_score::float8 AS consensus_score,
                       s.desks_reporting,
                       (GREATEST(s.bullish_desks, s.bearish_desks)::float8 / GREATEST(s.desks_reporting, 1)::float8) AS agreement_ratio,
                       bc.summary AS bear_critic_summary,
                       lead.summary AS lead_summary
                FROM v_user_consensus_signals s
                LEFT JOIN LATERAL (
                    SELECT summary FROM desk_verdicts
                    WHERE company_id = s.company_id AND desk_code = 'bear_critic'
                    ORDER BY as_of_ts DESC LIMIT 1
                ) bc ON true
                LEFT JOIN LATERAL (
                    SELECT summary FROM desk_verdicts
                    WHERE company_id = s.company_id AND desk_code <> 'bear_critic'
                    ORDER BY as_of_ts DESC LIMIT 1
                ) lead ON true
                WHERE s.user_id = %s AND s.company_id = ANY(%s)
                """,
                (user_id, held_cids),
            ).fetchall()
            live_signals = {int(r["company_id"]): dict(r) for r in sig_rows}

            ev_rows = conn.execute(
                """
                SELECT DISTINCT ON (company_id) company_id, event_type, event_date, title
                FROM corporate_events
                WHERE company_id = ANY(%s) AND event_date >= CURRENT_DATE
                ORDER BY company_id, event_date ASC
                """,
                (held_cids,),
            ).fetchall()
            next_events = {int(r["company_id"]): dict(r) for r in ev_rows}

            v_rows = conn.execute(
                """
                SELECT DISTINCT ON (company_id)
                       company_id,
                       ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = ANY(%s)
                ORDER BY company_id, trade_date DESC
                """,
                (held_cids,),
            ).fetchall()
            vol_map = {int(r["company_id"]): dict(r) for r in v_rows}

        # Pull top consensus buy/hedge candidates across the user's universe
        cand_rows = conn.execute(
            """
            SELECT s.company_id, c.ticker, c.name, c.sector,
                   s.consensus_score::float8 AS consensus_score,
                   s.desks_reporting,
                   (GREATEST(s.bullish_desks, s.bearish_desks)::float8 / GREATEST(s.desks_reporting, 1)::float8) AS agreement_ratio,
                   px.close::float8 AS spot_px,
                   osurf.iv30_pct,
                   osurf.iv_rank_52w,
                   ev.event_date AS next_event_date,
                   ev.event_type AS next_event_type,
                   lead.summary AS lead_thesis,
                   bc.summary AS bear_critic_thesis,
                   pa.id AS pending_approval_id,
                   pa.proposed_structure AS pending_proposal
            FROM v_user_consensus_signals s
            JOIN companies c ON c.id = s.company_id
            LEFT JOIN LATERAL (
                SELECT close FROM market_bars_1m
                WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
            ) px ON true
            LEFT JOIN LATERAL (
                SELECT ROUND((iv30 * 100.0)::numeric, 1)::float8 AS iv30_pct,
                       ROUND(iv_rank_252d::numeric, 0)::float8 AS iv_rank_52w
                FROM options_surface_daily
                WHERE company_id = c.id ORDER BY trade_date DESC LIMIT 1
            ) osurf ON true
            LEFT JOIN LATERAL (
                SELECT event_date, event_type FROM corporate_events
                WHERE company_id = c.id AND event_date >= CURRENT_DATE
                ORDER BY event_date ASC LIMIT 1
            ) ev ON true
            LEFT JOIN LATERAL (
                SELECT summary FROM desk_verdicts
                WHERE company_id = c.id AND desk_code <> 'bear_critic'
                ORDER BY as_of_ts DESC LIMIT 1
            ) lead ON true
            LEFT JOIN LATERAL (
                SELECT summary FROM desk_verdicts
                WHERE company_id = c.id AND desk_code = 'bear_critic'
                ORDER BY as_of_ts DESC LIMIT 1
            ) bc ON true
            LEFT JOIN LATERAL (
                SELECT id, proposed_structure FROM trade_approvals
                WHERE user_id = %s AND company_id = c.id AND decision = 'pending'
                ORDER BY created_at DESC LIMIT 1
            ) pa ON true
            WHERE s.user_id = %s
              AND ABS(s.consensus_score) >= %s
              AND px.close IS NOT NULL AND px.close > 0
            ORDER BY ABS(s.consensus_score) DESC, s.desks_reporting DESC
            LIMIT 280
            """,
            (user_id, user_id, max(0.35, float(prefs["min_consensus_buy"]) - 0.05)),
        ).fetchall()

    sell_actions, holds, metrics = evaluate_holdings_actions(
        open_trades, live_signals, next_events, vol_map, prefs
    )
    buy_recs = rank_buy_recommendations(
        [dict(r) for r in cand_rows],
        held_tickers,
        metrics,
        sell_actions,
        prefs,
        limit=10,
    )
    playbook = build_cadence_playbook(prefs, metrics, len(sell_actions))

    return {
        "preferences": prefs,
        "presets": [
            {"key": k, "label": v["label"], "tagline": v["tagline"]}
            for k, v in PORTFOLIO_PRESETS.items()
        ],
        "metrics": metrics,
        "playbook": playbook,
        "recommended_sells": sell_actions,
        "hold_strong": holds,
        "recommended_buys": buy_recs,
    }
