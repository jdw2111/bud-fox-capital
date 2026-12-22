"""Paper-Trading Book Mark-to-Market & 19-Desk Accuracy Scorecard Engine.

Provides:
  1. Live mark-to-market P&L (% return & R-multiple) for a user's private/shared
     paper book (`user_trades`) against TimescaleDB `market_bars_1m`.
  2. One-click trade closing with realized % and R-multiple persistence.
  3. 19-Desk Alpha & Accuracy Scorecard grading every directional specialist desk
     verdict (`stance <> 0`) against subsequent market closes (`market_bars_1m`).
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from bfc.db import Database

ET_TZ = ZoneInfo("America/New_York")
RISK_FREE_RATE = 0.042
OPTION_STRUCTURES = {
    "call_spread",
    "put_spread",
    "collar",
    "iron_condor",
    "calendar_spread",
    "long_straddle",
    "long_call",
    "long_put",
    "credit_spread",
    "put_credit_spread",
    "call_credit_spread",
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_option_greeks(
    spot: float,
    strike: float,
    t_years: float,
    iv: float,
    right: str,
    r: float = RISK_FREE_RATE,
) -> dict[str, float]:
    """Computes Black-Scholes price & Greeks (theta per calendar day, vega per +1% IV)."""
    is_call = str(right or "C").upper().startswith("C")
    S = max(float(spot), 1e-6)
    K = max(float(strike), 1e-6)
    T = max(float(t_years), 1.0 / 365.0)
    sig = min(max(float(iv), 0.02), 5.0)
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / (sig * sqrt_t)
    d2 = d1 - sig * sqrt_t
    nd1 = _norm_pdf(d1)
    disc = math.exp(-r * T)

    if is_call:
        price = S * _norm_cdf(d1) - K * disc * _norm_cdf(d2)
        delta = _norm_cdf(d1)
        theta_yr = -(S * nd1 * sig) / (2.0 * sqrt_t) - r * K * disc * _norm_cdf(d2)
    else:
        price = K * disc * _norm_cdf(-d2) - S * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
        theta_yr = -(S * nd1 * sig) / (2.0 * sqrt_t) + r * K * disc * _norm_cdf(-d2)

    gamma = nd1 / (S * sig * sqrt_t)
    vega_1pct = (S * nd1 * sqrt_t) / 100.0
    theta_day = theta_yr / 365.0
    return {
        "price": round(max(0.0, price), 4),
        "delta": round(delta, 4),
        "gamma": round(gamma, 5),
        "theta_day": round(theta_day, 4),
        "vega": round(vega_1pct, 4),
    }


def bs_implied_vol(
    target_price: float,
    spot: float,
    strike: float,
    t_years: float,
    right: str,
    r: float = RISK_FREE_RATE,
) -> float | None:
    """Solves Black-Scholes implied volatility (decimal) via bisection from option price."""
    if target_price <= 0 or spot <= 0 or strike <= 0 or t_years <= 0:
        return None
    is_call = str(right or "C").upper().startswith("C")
    disc = math.exp(-r * t_years)
    intrinsic = max(0.0, spot - strike * disc) if is_call else max(0.0, strike * disc - spot)
    if target_price <= intrinsic + 1e-4:
        return None
    lo, hi = 0.02, 4.0
    for _ in range(28):
        mid = 0.5 * (lo + hi)
        px = bs_option_greeks(spot, strike, t_years, mid, right, r)["price"]
        if px < target_price:
            lo = mid
        else:
            hi = mid
    sol = 0.5 * (lo + hi)
    return round(sol, 4) if 0.025 < sol < 3.95 else None


def _parse_iso_date(val: Any) -> date | None:
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def evaluate_option_position(
    trade: dict[str, Any],
    spot_px: float | None,
    chain_lookup: dict[tuple[int, str, float, str], dict[str, Any]],
    upcoming_events: list[dict[str, Any]] | None = None,
    *,
    today_et: date | None = None,
) -> dict[str, Any] | None:
    """Computes live OPRA spread mark, true option P&L, % of max profit, breakeven gauge, Greeks & signals."""
    skind = str(trade.get("structure_kind") or "").lower()
    if skind not in OPTION_STRUCTURES:
        return None

    spec = trade.get("structure_spec") or {}
    raw_legs = spec.get("legs") if isinstance(spec, dict) else None
    if not raw_legs or not isinstance(raw_legs, list):
        return {
            "has_legs": False,
            "legacy_unstructured": True,
            "structure_kind": skind,
            "signals": [{"kind": "warn", "label": "Legacy · No Strike Legs"}],
        }

    ref_today = today_et or datetime.now(ET_TZ).date()
    opened_dt = _parse_iso_date(trade.get("opened_at")) or ref_today
    entry_spot = float(trade["entry_px"]) if trade.get("entry_px") else None
    live_spot = float(spot_px) if spot_px else entry_spot
    cid = int(trade["company_id"])

    enriched_legs: list[dict[str, Any]] = []
    entry_net_debit = 0.0
    live_net_value = 0.0
    live_quotes_matched = 0
    latest_quote_ts: str | None = None
    dtes: list[int] = []
    expiries: list[date] = []
    spread_widths_pct: list[float] = []

    net_delta = 0.0
    net_gamma = 0.0
    net_theta_day = 0.0
    net_vega = 0.0
    primary_entry_iv: float | None = None
    primary_live_iv: float | None = None

    for lg in raw_legs:
        side = str(lg.get("side") or "BUY").upper()
        sign = 1.0 if side == "BUY" else -1.0
        right_full = str(lg.get("right") or "CALL").upper()
        right_ch = right_full[0] if right_full else "C"
        strike = float(lg.get("strike") or 0.0)
        exp_str = str(lg.get("expiry") or "")[:10]
        exp_dt = _parse_iso_date(exp_str)
        dte = max(0, (exp_dt - ref_today).days) if exp_dt else None
        if dte is not None:
            dtes.append(dte)
        if exp_dt is not None:
            expiries.append(exp_dt)

        # Entry mid from stored leg
        e_bid = float(lg["bid"]) if lg.get("bid") is not None else None
        e_ask = float(lg["ask"]) if lg.get("ask") is not None else None
        if lg.get("mid") is not None and float(lg["mid"]) > 0:
            entry_mid = float(lg["mid"])
        elif e_bid is not None and e_ask is not None and (e_bid + e_ask) > 0:
            entry_mid = round(0.5 * (e_bid + e_ask), 4)
        else:
            entry_mid = 0.0

        # Live OPRA snapshot match (exact strike within 0.01)
        snap = chain_lookup.get((cid, exp_str, round(strike, 2), right_ch))
        live_bid = float(snap["bid"]) if (snap and snap.get("bid") is not None) else None
        live_ask = float(snap["ask"]) if (snap and snap.get("ask") is not None) else None
        live_last = float(snap["last_price"]) if (snap and snap.get("last_price") is not None) else None
        live_oi = int(snap["open_interest"]) if (snap and snap.get("open_interest") is not None) else (int(lg["oi"]) if lg.get("oi") is not None else None)

        if snap:
            live_quotes_matched += 1
            if snap.get("ts"):
                ts_s = snap["ts"].isoformat() if hasattr(snap["ts"], "isoformat") else str(snap["ts"])
                if not latest_quote_ts or ts_s > latest_quote_ts:
                    latest_quote_ts = ts_s

        if live_bid is not None and live_ask is not None and live_bid > 0 and live_ask > 0:
            live_mid = round(0.5 * (live_bid + live_ask), 4)
            if live_mid > 0:
                spread_widths_pct.append(((live_ask - live_bid) / live_mid) * 100.0)
        elif live_last is not None and live_last > 0 and (live_ask is None or live_ask <= 0 or live_last <= live_ask * 1.15):
            live_mid = round(live_last, 4)
        elif live_ask is not None and live_ask > 0:
            # One-sided OPRA quote (bid=0): price via BS using snapshot IV (or 35%) clamped to [0.5*ask, ask]
            q_iv = float(snap["iv"]) if (snap and snap.get("iv") and float(snap["iv"]) > 0.05) else 0.35
            if q_iv > 5.0:
                q_iv /= 100.0
            t_q = max(dte if dte is not None else 30, 0.5) / 365.0
            bs_px = bs_option_greeks(live_spot or strike, strike, t_q, q_iv, right_ch)["price"]
            live_mid = round(min(live_ask, max(0.5 * live_ask, bs_px)), 4)
            spread_widths_pct.append(100.0)
        else:
            live_mid = entry_mid

        # IV & Greeks (prefer OPRA snapshot Greeks when present; fallback to exact Black-Scholes)
        raw_iv = float(snap["iv"]) if (snap and snap.get("iv") is not None and float(snap["iv"]) > 0.01) else None
        if raw_iv is not None and raw_iv > 5.0:
            raw_iv = raw_iv / 100.0
        t_live = max(dte if dte is not None else 30, 0.5) / 365.0
        if raw_iv is None and live_spot and live_mid > 0:
            raw_iv = bs_implied_vol(live_mid, live_spot, strike, t_live, right_ch)
        iv_used = raw_iv or 0.35

        # Entry IV back-solved from entry mid & entry spot at opened_at
        t_entry = max((exp_dt - opened_dt).days if exp_dt else 30, 1.0) / 365.0
        entry_iv = bs_implied_vol(entry_mid, entry_spot or live_spot or strike, strike, t_entry, right_ch) if entry_mid > 0 else None

        bs_g = bs_option_greeks(live_spot or strike, strike, t_live, iv_used, right_ch)
        leg_delta = float(snap["delta"]) if (snap and snap.get("delta") is not None) else bs_g["delta"]
        leg_gamma = float(snap["gamma"]) if (snap and snap.get("gamma") is not None) else bs_g["gamma"]
        leg_theta = float(snap["theta"]) if (snap and snap.get("theta") is not None) else bs_g["theta_day"]
        leg_vega = float(snap["vega"]) if (snap and snap.get("vega") is not None) else bs_g["vega"]

        net_delta += sign * leg_delta
        net_gamma += sign * leg_gamma
        net_theta_day += sign * leg_theta
        net_vega += sign * leg_vega
        entry_net_debit += sign * entry_mid
        live_net_value += sign * live_mid

        if side == "BUY" and primary_live_iv is None and raw_iv is not None:
            primary_live_iv = round(raw_iv * 100.0, 1)
            if entry_iv is not None:
                primary_entry_iv = round(entry_iv * 100.0, 1)

        enriched_legs.append({
            "side": side,
            "right": right_full,
            "strike": strike,
            "expiry": exp_str,
            "dte": dte,
            "entry_mid": round(entry_mid, 2),
            "live_bid": round(live_bid, 2) if live_bid is not None else None,
            "live_ask": round(live_ask, 2) if live_ask is not None else None,
            "live_mid": round(live_mid, 2),
            "open_interest": live_oi,
            "live_iv_pct": round(raw_iv * 100.0, 1) if raw_iv is not None else None,
            "entry_iv_pct": round(entry_iv * 100.0, 1) if entry_iv is not None else None,
            "delta": round(leg_delta, 3),
            "theta_day": round(leg_theta, 3),
            "vega": round(leg_vega, 3),
            "spread_width_pct": round(((live_ask - live_bid) / live_mid) * 100.0, 1) if (live_bid and live_ask and live_mid > 0) else None,
        })

    # Spread economics (debit vs credit)
    is_credit = entry_net_debit < 0
    entry_cost_abs = abs(entry_net_debit)
    live_val_abs = abs(live_net_value)

    long_legs = [l for l in enriched_legs if l["side"] == "BUY"]
    short_legs = [l for l in enriched_legs if l["side"] == "SELL"]
    width: float | None = None
    if len(long_legs) == 1 and len(short_legs) == 1 and long_legs[0]["right"] == short_legs[0]["right"]:
        width = abs(long_legs[0]["strike"] - short_legs[0]["strike"])
    elif len(enriched_legs) == 4:
        # Iron condor max wing width
        call_ks = sorted(l["strike"] for l in enriched_legs if l["right"].startswith("C"))
        put_ks = sorted(l["strike"] for l in enriched_legs if l["right"].startswith("P"))
        widths = [abs(ks[-1] - ks[0]) for ks in (call_ks, put_ks) if len(ks) >= 2]
        width = max(widths) if widths else None

    if is_credit:
        max_profit_ps = max(0.01, entry_cost_abs)
        max_loss_ps = max(0.01, (width - entry_cost_abs) if (width and width > entry_cost_abs) else entry_cost_abs * 2.0)
        # Positive P&L when buyback cost < entry credit
        option_pnl_ps = entry_cost_abs - live_val_abs
    else:
        max_loss_ps = max(0.01, entry_cost_abs)
        max_profit_ps = max(0.01, width - entry_cost_abs) if (width and width > entry_cost_abs) else None
        option_pnl_ps = live_net_value - entry_net_debit

    # Contract count from private_notional_usd or pct_portfolio_wt (% of $100K paper baseline)
    notional_usd = (
        float(trade["private_notional_usd"])
        if trade.get("private_notional_usd")
        else round((float(trade.get("pct_portfolio_wt") or 1.5) / 100.0) * 100000.0, 2)
    )
    contracts = max(1, round(notional_usd / (max_loss_ps * 100.0)))
    max_loss_usd = round(max_loss_ps * 100.0 * contracts, 0)
    max_profit_usd = round(max_profit_ps * 100.0 * contracts, 0) if max_profit_ps else None
    option_pnl_usd = round(option_pnl_ps * 100.0 * contracts, 0)
    option_return_pct = round((option_pnl_ps / max_loss_ps) * 100.0, 1)
    option_r = round(option_pnl_ps / max_loss_ps, 2)
    pct_of_max_profit = round((option_pnl_ps / max_profit_ps) * 100.0, 1) if max_profit_ps else None

    # Breakeven & Payoff Zone Gauge (vertical call / put spreads)
    breakeven: float | None = None
    long_strike: float | None = None
    short_strike: float | None = None
    zone_label = ""
    zone_status = "neutral"  # otm | building | profit | max_profit
    dist_to_be_pct: float | None = None
    gauge_spot_pct: float | None = None
    gauge_be_pct: float | None = None
    gauge_long_pct: float | None = None
    gauge_short_pct: float | None = None

    if len(long_legs) == 1 and len(short_legs) == 1 and width and width > 0 and live_spot:
        lk = long_legs[0]["strike"]
        sk = short_legs[0]["strike"]
        long_strike, short_strike = lk, sk
        is_call_sp = long_legs[0]["right"].startswith("C")
        if is_call_sp and lk < sk:
            # Bull call debit spread: profit rises as spot goes lk -> be -> sk
            breakeven = round(lk + entry_cost_abs, 2)
            dist_to_be_pct = round(((live_spot - breakeven) / live_spot) * 100.0, 1)
            lo_b = lk - 0.35 * width
            hi_b = sk + 0.15 * width
            span = max(hi_b - lo_b, 0.01)
            gauge_long_pct = round(max(0.0, min(100.0, (lk - lo_b) / span * 100.0)), 1)
            gauge_be_pct = round(max(0.0, min(100.0, (breakeven - lo_b) / span * 100.0)), 1)
            gauge_short_pct = round(max(0.0, min(100.0, (sk - lo_b) / span * 100.0)), 1)
            gauge_spot_pct = round(max(0.0, min(100.0, (live_spot - lo_b) / span * 100.0)), 1)
            if live_spot >= sk:
                zone_label, zone_status = "Max Profit Zone", "max_profit"
            elif live_spot >= breakeven:
                zone_label, zone_status = f"In Profit (+{dist_to_be_pct:.1f}% above BE)", "profit"
            elif live_spot >= lk:
                zone_label, zone_status = f"ITM · {abs(dist_to_be_pct):.1f}% to BE", "building"
            else:
                zone_label, zone_status = f"OTM · {abs(dist_to_be_pct):.1f}% to BE", "otm"
        elif (not is_call_sp) and lk > sk:
            # Bear put debit spread: profit rises as spot falls lk -> be -> sk
            breakeven = round(lk - entry_cost_abs, 2)
            dist_to_be_pct = round(((breakeven - live_spot) / live_spot) * 100.0, 1)
            # Map left-to-right from unfavorable (above lk) -> lk -> be -> sk (max profit on right!)
            hi_b = lk + 0.35 * width
            lo_b = sk - 0.15 * width
            span = max(hi_b - lo_b, 0.01)
            gauge_long_pct = round(max(0.0, min(100.0, (hi_b - lk) / span * 100.0)), 1)
            gauge_be_pct = round(max(0.0, min(100.0, (hi_b - breakeven) / span * 100.0)), 1)
            gauge_short_pct = round(max(0.0, min(100.0, (hi_b - sk) / span * 100.0)), 1)
            gauge_spot_pct = round(max(0.0, min(100.0, (hi_b - live_spot) / span * 100.0)), 1)
            if live_spot <= sk:
                zone_label, zone_status = "Max Profit Zone", "max_profit"
            elif live_spot <= breakeven:
                zone_label, zone_status = f"In Profit (+{dist_to_be_pct:.1f}% past BE)", "profit"
            elif live_spot <= lk:
                zone_label, zone_status = f"ITM · {abs(dist_to_be_pct):.1f}% to BE", "building"
            else:
                zone_label, zone_status = f"OTM · {abs(dist_to_be_pct):.1f}% to BE", "otm"

    nearest_dte = min(dtes) if dtes else None
    nearest_exp = min(expiries) if expiries else None

    # Check if any binary catalyst falls on or before expiration
    catalyst_collision: dict[str, Any] | None = None
    if nearest_exp and upcoming_events:
        for ev in upcoming_events:
            ev_dt = _parse_iso_date(ev.get("event_date"))
            if ev_dt and ref_today <= ev_dt <= nearest_exp:
                catalyst_collision = {
                    "event_type": ev.get("event_type"),
                    "event_date": ev_dt.isoformat(),
                    "days_to_event": (ev_dt - ref_today).days,
                    "title": ev.get("title"),
                }
                break

    iv_chg_pts = (
        round(primary_live_iv - primary_entry_iv, 1)
        if (primary_live_iv is not None and primary_entry_iv is not None)
        else None
    )
    avg_spread_width = round(sum(spread_widths_pct) / len(spread_widths_pct), 1) if spread_widths_pct else None

    # Actionable options signals
    signals: list[dict[str, str]] = []
    if pct_of_max_profit is not None and pct_of_max_profit >= 60.0:
        signals.append({"kind": "profit", "label": f"Take Profit ({pct_of_max_profit:.0f}% Max)"})
    if nearest_dte is not None:
        if nearest_dte <= 5:
            signals.append({"kind": "danger", "label": f"Auto-Exit Zone ({nearest_dte}D)"})
        elif nearest_dte <= 10:
            signals.append({"kind": "warn", "label": f"Roll / Expiry ({nearest_dte}D)"})
    if catalyst_collision:
        signals.append({
            "kind": "warn",
            "label": f"{str(catalyst_collision['event_type'] or 'Event').upper()} in {catalyst_collision['days_to_event']}D (Pre-Exp)",
        })
    if iv_chg_pts is not None and iv_chg_pts <= -4.0 and option_return_pct < 0:
        signals.append({"kind": "warn", "label": f"IV Crush ({iv_chg_pts:+.1f}v)"})
    if avg_spread_width is not None and avg_spread_width >= 28.0:
        signals.append({"kind": "muted", "label": f"Wide Spread ({avg_spread_width:.0f}%)"})

    position_delta_shares = round(net_delta * 100.0 * contracts, 1)
    position_delta_dollars = round(position_delta_shares * (live_spot or 0.0), 0)
    daily_theta_usd = round(net_theta_day * 100.0 * contracts, 2)
    net_vega_usd = round(net_vega * 100.0 * contracts, 2)

    return {
        "has_legs": True,
        "legacy_unstructured": False,
        "structure_kind": skind,
        "is_credit": is_credit,
        "contracts": contracts,
        "entry_net_px": round(entry_cost_abs, 2),
        "live_net_px": round(live_val_abs, 2),
        "live_quotes_matched": live_quotes_matched,
        "legs_count": len(enriched_legs),
        "quote_ts": latest_quote_ts,
        "width": round(width, 2) if width else None,
        "max_loss_usd": max_loss_usd,
        "max_profit_usd": max_profit_usd,
        "option_pnl_ps": round(option_pnl_ps, 2),
        "option_pnl_usd": option_pnl_usd,
        "option_return_pct": option_return_pct,
        "option_r": option_r,
        "pct_of_max_profit": pct_of_max_profit,
        "dte": nearest_dte,
        "expiry": nearest_exp.isoformat() if nearest_exp else None,
        "breakeven": breakeven,
        "long_strike": long_strike,
        "short_strike": short_strike,
        "dist_to_be_pct": dist_to_be_pct,
        "zone_label": zone_label,
        "zone_status": zone_status,
        "gauge": {
            "spot_pct": gauge_spot_pct,
            "be_pct": gauge_be_pct,
            "long_pct": gauge_long_pct,
            "short_pct": gauge_short_pct,
        } if gauge_spot_pct is not None else None,
        "net_delta": round(net_delta, 3),
        "position_delta_shares": position_delta_shares,
        "position_delta_dollars": position_delta_dollars,
        "daily_theta_usd": daily_theta_usd,
        "net_vega_usd": net_vega_usd,
        "entry_iv_pct": primary_entry_iv,
        "live_iv_pct": primary_live_iv,
        "iv_chg_pts": iv_chg_pts,
        "avg_spread_width_pct": avg_spread_width,
        "catalyst_before_expiry": catalyst_collision,
        "signals": signals,
        "legs": enriched_legs,
    }


def compute_directional_return_pct(entry_px: float, current_px: float, direction: str) -> float:
    if entry_px <= 0 or current_px <= 0:
        return 0.0
    raw = (current_px / entry_px - 1.0) * 100.0
    return round(-raw if direction == "bearish" else raw, 2)


def compute_r_multiple(return_pct: float, risk_r_budget: float = 1.0, stop_pct: float = 5.0) -> float:
    """Approximates R-multiple assuming a disciplined base stop (default 5% equity move = 1R)."""
    if stop_pct <= 0:
        return 0.0
    return round((return_pct / stop_pct) * max(0.25, risk_r_budget), 2)


def fetch_user_paper_book(admin_db: Database, app_db: Database, user_id: UUID) -> dict[str, Any]:
    """Returns RLS-enforced paper trades with live SIP equity + OPRA options spread marks, Greeks & summary stats."""
    with app_db.user_rls_transaction(user_id) as conn:
        trades = conn.execute(
            """
            SELECT t.id, t.company_id, c.ticker, c.name, c.sector,
                   t.structure_kind, t.structure_spec, t.direction, t.visibility,
                   t.pct_portfolio_wt::float8 AS pct_portfolio_wt,
                   t.risk_r_budget::float8 AS risk_r_budget,
                   t.private_notional_usd::float8 AS private_notional_usd,
                   t.entry_px::float8 AS entry_px,
                   t.exit_px::float8 AS exit_px,
                   t.realized_pct::float8 AS realized_pct,
                   t.realized_r::float8 AS realized_r,
                   t.status, t.thesis_note, t.opened_at, t.closed_at
            FROM user_trades t
            JOIN companies c ON c.id = t.company_id
            WHERE t.user_id = %s
            ORDER BY (t.status = 'open') DESC, t.opened_at DESC
            LIMIT 100
            """,
            (user_id,),
        ).fetchall()

    company_ids = list({r["company_id"] for r in trades})
    latest_px: dict[int, float] = {}
    chain_lookup: dict[tuple[int, str, float, str], dict[str, Any]] = {}
    events_by_cid: dict[int, list[dict[str, Any]]] = {}

    if company_ids:
        with admin_db.connection() as conn:
            px_rows = conn.execute(
                """
                SELECT DISTINCT ON (company_id) company_id, close::float8 AS close
                FROM market_bars_1m
                WHERE company_id = ANY(%s)
                ORDER BY company_id, ts DESC
                """,
                (company_ids,),
            ).fetchall()
            latest_px = {r["company_id"]: float(r["close"]) for r in px_rows}

            # Pull latest OPRA chain snapshots for all relevant option legs in a single batch query
            opt_cids = list({
                int(r["company_id"])
                for r in trades
                if str(r.get("structure_kind") or "").lower() in OPTION_STRUCTURES
                and isinstance(r.get("structure_spec"), dict)
                and r["structure_spec"].get("legs")
            })
            if opt_cids:
                opt_exps = sorted({
                    str(lg.get("expiry"))[:10]
                    for r in trades
                    if isinstance(r.get("structure_spec"), dict)
                    for lg in (r["structure_spec"].get("legs") or [])
                    if lg.get("expiry")
                })
                if opt_exps:
                    snap_rows = conn.execute(
                        """
                        SELECT DISTINCT ON (company_id, expiry_date, strike, option_right)
                               company_id, expiry_date, strike::float8 AS strike, option_right,
                               bid::float8 AS bid, ask::float8 AS ask, last_price::float8 AS last_price,
                               open_interest, iv::float8 AS iv,
                               delta::float8 AS delta, gamma::float8 AS gamma,
                               theta::float8 AS theta, vega::float8 AS vega, ts
                        FROM options_chain_snapshots
                        WHERE company_id = ANY(%s)
                          AND expiry_date = ANY(%s::date[])
                        ORDER BY company_id, expiry_date, strike, option_right, ts DESC
                        """,
                        (opt_cids, opt_exps),
                    ).fetchall()
                    for sr in snap_rows:
                        key = (
                            int(sr["company_id"]),
                            sr["expiry_date"].isoformat(),
                            round(float(sr["strike"]), 2),
                            str(sr["option_right"]).upper()[:1],
                        )
                        chain_lookup[key] = dict(sr)

            # Pull upcoming binary corporate events to flag catalyst-before-expiry collisions
            ev_rows = conn.execute(
                """
                SELECT company_id, event_type, event_date, title
                FROM corporate_events
                WHERE company_id = ANY(%s)
                  AND is_binary = TRUE
                  AND event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + INTERVAL '120 days')
                ORDER BY event_date ASC
                """,
                (company_ids,),
            ).fetchall()
            for er in ev_rows:
                events_by_cid.setdefault(int(er["company_id"]), []).append(dict(er))

    enriched: list[dict[str, Any]] = []
    returns_all: list[float] = []
    r_all: list[float] = []
    wins = 0
    open_count = 0
    closed_count = 0
    realized_pnl_total = 0.0
    unrealized_pnl_total = 0.0
    closed_wins = 0
    closed_losses = 0

    # Options Book Rollup accumulators
    opt_open_cnt = 0
    opt_structured_cnt = 0
    opt_legacy_cnt = 0
    opt_risk_usd = 0.0
    opt_max_prof_usd = 0.0
    opt_pnl_usd = 0.0
    opt_delta_dollars = 0.0
    opt_theta_day = 0.0
    opt_vega_usd = 0.0
    opt_dtes: list[tuple[int, str]] = []
    opt_alerts_cnt = 0
    today_et = datetime.now(ET_TZ).date()

    for t in trades:
        item = dict(t)
        mark = latest_px.get(t["company_id"])
        item["mark_px"] = round(mark, 2) if mark else None
        is_opt = str(t.get("structure_kind") or "").lower() in OPTION_STRUCTURES
        item["is_option"] = is_opt
        spec = t.get("structure_spec") if isinstance(t.get("structure_spec"), dict) else {}
        rclose = spec.get("realized_close") if isinstance(spec.get("realized_close"), dict) else None
        item["realized_close"] = rclose

        notional_usd = (
            float(t["private_notional_usd"])
            if t.get("private_notional_usd")
            else round((float(t.get("pct_portfolio_wt") or 1.5) / 100.0) * 100000.0, 2)
        )

        ref_spot = float(t["exit_px"]) if (t["status"] != "open" and t.get("exit_px")) else mark
        stock_ret = (
            compute_directional_return_pct(t["entry_px"], ref_spot, t["direction"])
            if (t["entry_px"] and ref_spot)
            else 0.0
        )
        item["stock_pct"] = stock_ret

        opt_eval = (
            evaluate_option_position(
                item,
                ref_spot,
                chain_lookup,
                events_by_cid.get(int(t["company_id"])),
                today_et=today_et,
            )
            if is_opt
            else None
        )
        item["options"] = opt_eval

        if t["status"] == "open":
            open_count += 1
            if opt_eval and opt_eval.get("has_legs") and opt_eval.get("live_quotes_matched", 0) > 0:
                ret = float(opt_eval["option_return_pct"])
                rmult = float(opt_eval["option_r"])
                pnl_usd = float(opt_eval.get("option_pnl_usd") or 0.0)
                alloc_usd = float(opt_eval.get("max_loss_usd") or notional_usd)
                item["mark_source"] = "opra_spread"
            elif t["entry_px"] and mark:
                ret = stock_ret
                rmult = compute_r_multiple(ret, t["risk_r_budget"] or 1.0)
                alloc_usd = notional_usd
                pnl_usd = round(alloc_usd * (ret / 100.0), 0)
                item["mark_source"] = "underlying_sip"
            else:
                ret, rmult, pnl_usd, alloc_usd = 0.0, 0.0, 0.0, notional_usd
                item["mark_source"] = "none"
            item["live_pct"] = ret
            item["live_r"] = rmult
            item["pnl_usd"] = round(pnl_usd, 0)
            item["allocated_usd"] = round(alloc_usd, 0)
            unrealized_pnl_total += pnl_usd
            returns_all.append(ret)
            r_all.append(rmult)
            if ret > 0:
                wins += 1

            if is_opt:
                opt_open_cnt += 1
                if opt_eval and opt_eval.get("has_legs"):
                    opt_structured_cnt += 1
                    opt_risk_usd += float(opt_eval.get("max_loss_usd") or 0.0)
                    opt_max_prof_usd += float(opt_eval.get("max_profit_usd") or 0.0)
                    opt_pnl_usd += float(opt_eval.get("option_pnl_usd") or 0.0)
                    opt_delta_dollars += float(opt_eval.get("position_delta_dollars") or 0.0)
                    opt_theta_day += float(opt_eval.get("daily_theta_usd") or 0.0)
                    opt_vega_usd += float(opt_eval.get("net_vega_usd") or 0.0)
                    if opt_eval.get("dte") is not None and opt_eval.get("expiry"):
                        opt_dtes.append((int(opt_eval["dte"]), str(opt_eval["expiry"])))
                    if opt_eval.get("signals"):
                        opt_alerts_cnt += 1
                else:
                    opt_legacy_cnt += 1
        else:
            closed_count += 1
            ret = float(t["realized_pct"]) if t["realized_pct"] is not None else 0.0
            rmult = float(t["realized_r"]) if t["realized_r"] is not None else 0.0
            if rclose and rclose.get("realized_pnl_usd") is not None:
                pnl_usd = float(rclose["realized_pnl_usd"])
                alloc_usd = float(rclose.get("max_loss_usd") or rclose.get("allocated_usd") or notional_usd)
            else:
                alloc_usd = float(opt_eval["max_loss_usd"]) if (opt_eval and opt_eval.get("max_loss_usd")) else notional_usd
                pnl_usd = round(alloc_usd * (ret / 100.0), 0)
            item["live_pct"] = ret
            item["live_r"] = rmult
            item["pnl_usd"] = round(pnl_usd, 0)
            item["realized_pnl_usd"] = round(pnl_usd, 0)
            item["allocated_usd"] = round(alloc_usd, 0)
            item["mark_source"] = "realized"
            realized_pnl_total += pnl_usd
            returns_all.append(ret)
            r_all.append(rmult)
            if ret > 0:
                wins += 1
                closed_wins += 1
            elif ret < 0:
                closed_losses += 1
        enriched.append(item)

    total = len(enriched)
    # Build chronological cumulative R-multiple & % return equity curve
    chrono = sorted(enriched, key=lambda x: str(x.get("closed_at") or x.get("opened_at") or ""))
    cum_r = 0.0
    cum_pct = 0.0
    equity_curve: list[dict[str, Any]] = [{"label": "Start", "cum_r": 0.0, "cum_pct": 0.0, "ticker": ""}]
    for tr in chrono:
        cum_r = round(cum_r + float(tr.get("live_r") or 0.0), 2)
        cum_pct = round(cum_pct + float(tr.get("live_pct") or 0.0), 2)
        ts_lbl = str(tr.get("closed_at") or tr.get("opened_at") or "")[:10]
        equity_curve.append(
            {
                "label": ts_lbl or tr["ticker"],
                "ticker": tr["ticker"],
                "cum_r": cum_r,
                "cum_pct": cum_pct,
                "status": tr["status"],
            }
        )

    nearest_dte_val: int | None = None
    nearest_exp_str: str | None = None
    if opt_dtes:
        nearest_dte_val, nearest_exp_str = min(opt_dtes, key=lambda x: x[0])

    options_summary = {
        "open_options_count": opt_open_cnt,
        "structured_count": opt_structured_cnt,
        "legacy_count": opt_legacy_cnt,
        "capital_at_risk_usd": round(opt_risk_usd, 0),
        "max_profit_usd": round(opt_max_prof_usd, 0),
        "unrealized_pnl_usd": round(opt_pnl_usd, 0),
        "unrealized_pnl_pct": round((opt_pnl_usd / opt_risk_usd) * 100.0, 1) if opt_risk_usd > 0 else 0.0,
        "net_delta_dollars": round(opt_delta_dollars, 0),
        "daily_theta_usd": round(opt_theta_day, 2),
        "net_vega_usd": round(opt_vega_usd, 2),
        "nearest_dte": nearest_dte_val,
        "nearest_expiry": nearest_exp_str,
        "alerts_count": opt_alerts_cnt,
    }

    return {
        "summary": {
            "total_trades": total,
            "open_trades": open_count,
            "closed_trades": closed_count,
            "closed_wins": closed_wins,
            "closed_losses": closed_losses,
            "realized_pnl_usd": round(realized_pnl_total, 0),
            "unrealized_pnl_usd": round(unrealized_pnl_total, 0),
            "win_rate_pct": round(100.0 * wins / total, 1) if total else None,
            "avg_return_pct": round(sum(returns_all) / total, 2) if total else None,
            "total_r": round(sum(r_all), 2) if total else 0.0,
            "options_summary": options_summary,
        },
        "equity_curve": equity_curve,
        "trades": enriched,
    }


def close_paper_trade(
    admin_db: Database,
    app_db: Database,
    *,
    user_id: UUID,
    trade_id: UUID,
    exit_px: float | None = None,
) -> dict[str, Any] | None:
    """Closes an open trade at explicit exit_px or live OPRA/SIP mark and stores realized %, R, and dollar P&L."""
    import json as _json

    with app_db.user_rls_transaction(user_id) as conn:
        t = conn.execute(
            """
            SELECT id, company_id, structure_kind, structure_spec, direction,
                   entry_px::float8 AS entry_px,
                   risk_r_budget::float8 AS risk_r_budget,
                   pct_portfolio_wt::float8 AS pct_portfolio_wt,
                   private_notional_usd::float8 AS private_notional_usd,
                   opened_at, status
            FROM user_trades
            WHERE id = %s AND user_id = %s
            """,
            (trade_id, user_id),
        ).fetchone()
    if not t or t["status"] != "open":
        return None

    px = exit_px
    if px is None:
        with admin_db.connection() as conn:
            row = conn.execute(
                "SELECT close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
                (t["company_id"],),
            ).fetchone()
            px = float(row["close"]) if row else t["entry_px"]

    stock_ret = compute_directional_return_pct(t["entry_px"] or 0.0, px or 0.0, t["direction"]) if (t["entry_px"] and px) else 0.0
    notional_usd = (
        float(t["private_notional_usd"])
        if t.get("private_notional_usd")
        else round((float(t.get("pct_portfolio_wt") or 1.5) / 100.0) * 100000.0, 2)
    )

    spec = dict(t["structure_spec"]) if isinstance(t.get("structure_spec"), dict) else {}
    skind = str(t.get("structure_kind") or "").lower()
    is_opt = skind in OPTION_STRUCTURES and isinstance(spec.get("legs"), list) and len(spec["legs"]) > 0

    ret = stock_ret
    rmult = compute_r_multiple(ret, t["risk_r_budget"] or 1.0)
    realized_pnl_usd = round(notional_usd * (ret / 100.0), 0)
    realized_close: dict[str, Any] = {
        "mark_source": "underlying_sip",
        "exit_spot_px": round(float(px), 2) if px else None,
        "stock_pct": stock_ret,
        "allocated_usd": round(notional_usd, 0),
        "realized_pnl_usd": realized_pnl_usd,
    }

    if is_opt and exit_px is None:
        opt_exps = sorted({str(lg.get("expiry"))[:10] for lg in spec["legs"] if lg.get("expiry")})
        chain_lookup: dict[tuple[int, str, float, str], dict[str, Any]] = {}
        if opt_exps:
            with admin_db.connection() as conn:
                snap_rows = conn.execute(
                    """
                    SELECT DISTINCT ON (company_id, expiry_date, strike, option_right)
                           company_id, expiry_date, strike::float8 AS strike, option_right,
                           bid::float8 AS bid, ask::float8 AS ask, last_price::float8 AS last_price,
                           open_interest, iv::float8 AS iv,
                           delta::float8 AS delta, gamma::float8 AS gamma,
                           theta::float8 AS theta, vega::float8 AS vega, ts
                    FROM options_chain_snapshots
                    WHERE company_id = %s AND expiry_date = ANY(%s::date[])
                    ORDER BY company_id, expiry_date, strike, option_right, ts DESC
                    """,
                    (t["company_id"], opt_exps),
                ).fetchall()
                for sr in snap_rows:
                    key = (
                        int(sr["company_id"]),
                        sr["expiry_date"].isoformat(),
                        round(float(sr["strike"]), 2),
                        str(sr["option_right"]).upper()[:1],
                    )
                    chain_lookup[key] = dict(sr)
        opt_eval = evaluate_option_position(dict(t), px, chain_lookup)
        if opt_eval and opt_eval.get("has_legs") and opt_eval.get("live_quotes_matched", 0) > 0:
            ret = float(opt_eval["option_return_pct"])
            rmult = float(opt_eval["option_r"])
            realized_pnl_usd = float(opt_eval["option_pnl_usd"])
            realized_close = {
                "mark_source": "opra_spread",
                "is_credit": opt_eval["is_credit"],
                "contracts": opt_eval["contracts"],
                "entry_net_px": opt_eval["entry_net_px"],
                "exit_net_px": opt_eval["live_net_px"],
                "exit_spot_px": round(float(px), 2) if px else None,
                "stock_pct": stock_ret,
                "max_loss_usd": opt_eval["max_loss_usd"],
                "max_profit_usd": opt_eval["max_profit_usd"],
                "realized_pnl_usd": round(realized_pnl_usd, 0),
                "pct_of_max_profit": opt_eval["pct_of_max_profit"],
            }

    spec["realized_close"] = realized_close
    with app_db.user_rls_transaction(user_id) as conn:
        updated = conn.execute(
            """
            UPDATE user_trades
            SET status = 'closed',
                exit_px = %s,
                realized_pct = %s,
                realized_r = %s,
                structure_spec = %s::jsonb,
                closed_at = now()
            WHERE id = %s AND user_id = %s
            RETURNING id, status, exit_px::float8 AS exit_px, realized_pct::float8 AS realized_pct,
                      realized_r::float8 AS realized_r, closed_at
            """,
            (px, ret, rmult, _json.dumps(spec, default=str), trade_id, user_id),
        ).fetchone()
    if not updated:
        return None
    out = dict(updated)
    out["realized_pnl_usd"] = round(realized_pnl_usd, 0)
    out["exit_net_px"] = realized_close.get("exit_net_px")
    return out


def compute_desk_scorecard(admin_db: Database) -> list[dict[str, Any]]:
    """Grades all 19 specialist desks on activity, conviction, provenance & forward market hit rate."""
    with admin_db.connection() as conn:
        rows = conn.execute(
            """
            WITH verdict_perf AS (
                SELECT
                    v.desk_code,
                    v.stance,
                    v.confidence::float8 AS confidence,
                    n.verified_provenance,
                    b0.close::float8 AS entry_close,
                    b_now.close::float8 AS latest_close,
                    CASE
                        WHEN b0.close > 0 AND b_now.close > 0 AND b_now.ts > b0.ts AND v.stance <> 0 THEN
                            ((b_now.close / b0.close) - 1.0) * 100.0 * CASE WHEN v.stance > 0 THEN 1.0 ELSE -1.0 END
                        ELSE NULL
                    END AS dir_ret_pct
                FROM desk_verdicts v
                JOIN exploration_nodes n ON n.id = v.node_id
                LEFT JOIN LATERAL (
                    SELECT ts, close FROM market_bars_1m
                    WHERE company_id = v.company_id AND ts <= v.as_of_ts
                    ORDER BY ts DESC LIMIT 1
                ) b0 ON true
                LEFT JOIN LATERAL (
                    SELECT ts, close FROM market_bars_1m
                    WHERE company_id = v.company_id
                    ORDER BY ts DESC LIMIT 1
                ) b_now ON true
            )
            SELECT
                dr.code AS desk_code,
                dr.name AS desk_name,
                dr.category,
                dr.default_weight::float8 AS default_weight,
                COUNT(vp.desk_code) AS total_verdicts,
                COUNT(*) FILTER (WHERE vp.stance > 0) AS bull_calls,
                COUNT(*) FILTER (WHERE vp.stance < 0) AS bear_calls,
                COUNT(*) FILTER (WHERE vp.stance = 0) AS neutral_calls,
                ROUND(AVG(vp.confidence)::NUMERIC, 3)::float8 AS avg_confidence,
                ROUND(100.0 * AVG(CASE WHEN vp.verified_provenance THEN 1.0 ELSE 0.0 END), 1)::float8 AS provenance_pct,
                COUNT(vp.dir_ret_pct) AS graded_calls,
                ROUND(100.0 * AVG(CASE WHEN vp.dir_ret_pct > 0 THEN 1.0 WHEN vp.dir_ret_pct IS NOT NULL THEN 0.0 END), 1)::float8 AS hit_rate_pct,
                ROUND(AVG(vp.dir_ret_pct)::NUMERIC, 2)::float8 AS avg_dir_return_pct
            FROM desk_registry dr
            LEFT JOIN verdict_perf vp ON vp.desk_code = dr.code
            WHERE dr.enabled AND dr.category <> 'structuring'
            GROUP BY dr.code, dr.name, dr.category, dr.default_weight
            ORDER BY graded_calls DESC, hit_rate_pct DESC NULLS LAST, total_verdicts DESC, dr.code ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


def compute_recommended_desk_weights(admin_db: Database) -> dict[str, Any]:
    """Computes calibrated desk weight suggestions from live hit rate & provenance hygiene.

    Bounded cleanly to [0.40, 2.00]:
      - Starts from each desk's `default_weight`
      - Rewards desks with >=55% directional hit rate & >=85% verified provenance
      - Gently down-weights desks with <45% hit rate or weak provenance (<60%)
      - Always keeps `bear_critic` >= 1.25 (mandatory risk discipline)
    """
    scorecard = compute_desk_scorecard(admin_db)
    recommended: dict[str, float] = {}
    details: list[dict[str, Any]] = []

    for r in scorecard:
        code = r["desk_code"]
        base = float(r.get("default_weight") or 1.0)
        mult = 1.0
        reasons: list[str] = []

        prov = r.get("provenance_pct")
        if prov is not None:
            if prov >= 90.0:
                mult *= 1.10
                reasons.append(f"high provenance ({prov}%)")
            elif prov < 60.0:
                mult *= 0.75
                reasons.append(f"low provenance ({prov}%)")

        graded = int(r.get("graded_calls") or 0)
        hr = r.get("hit_rate_pct")
        if graded >= 3 and hr is not None:
            if hr >= 65.0:
                mult *= 1.35
                reasons.append(f"strong hit rate ({hr}% on {graded} calls)")
            elif hr >= 55.0:
                mult *= 1.15
                reasons.append(f"positive hit rate ({hr}%)")
            elif hr < 42.0:
                mult *= 0.70
                reasons.append(f"weak hit rate ({hr}%)")
        else:
            reasons.append("awaiting >=3 graded closes (using provenance + prior)")

        w = round(min(2.0, max(0.4, base * mult)), 2)
        if code == "bear_critic":
            w = max(1.25, w)
        recommended[code] = w
        details.append(
            {
                "desk_code": code,
                "desk_name": r["desk_name"],
                "default_weight": base,
                "recommended_weight": w,
                "delta": round(w - base, 2),
                "reason": "; ".join(reasons),
            }
        )

    return {"recommended_weights": recommended, "details": details}


def fetch_price_context_batch(admin_db: Database, company_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Computes latest close, 52W high/low, range %, 1M/1Y returns, and 6M sparkline per company."""
    ids = list(dict.fromkeys(int(x) for x in company_ids if x))
    if not ids:
        return {}
    with admin_db.connection() as conn:
        rows = conn.execute(
            """
            SELECT company_id, ts::date AS d, high::float8 AS high, low::float8 AS low, close::float8 AS close
            FROM market_bars_1m
            WHERE company_id = ANY(%s) AND ts >= now() - INTERVAL '380 days'
            ORDER BY company_id, ts ASC
            """,
            (ids,),
        ).fetchall()

    by_cid: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        by_cid.setdefault(int(r["company_id"]), []).append(r)

    out: dict[int, dict[str, Any]] = {}
    for cid, bars in by_cid.items():
        closes = [b["close"] for b in bars if b["close"] and b["close"] > 0]
        if not closes:
            continue
        latest = closes[-1]
        win_252 = bars[-252:]
        low_52w = min(b["low"] for b in win_252 if b["low"] and b["low"] > 0)
        high_52w = max(b["high"] for b in win_252 if b["high"] and b["high"] > 0)
        span = max(0.0001, high_52w - low_52w)
        pos_pct = round(max(0.0, min(100.0, ((latest - low_52w) / span) * 100.0)), 1)
        ret_1m = round(((latest / closes[-22]) - 1.0) * 100.0, 1) if len(closes) > 22 else None
        ret_1y = round(((latest / closes[0]) - 1.0) * 100.0, 1) if len(closes) >= 120 else None

        # Sample ~26 evenly spaced closes over last ~126 trading days (~6 months) for crisp SVG sparkline
        sub_6m = closes[-126:]
        step = max(1, len(sub_6m) // 25)
        spark = [round(sub_6m[i], 2) for i in range(0, len(sub_6m), step)]
        if spark[-1] != round(latest, 2):
            spark.append(round(latest, 2))

        out[cid] = {
            "close": round(latest, 2),
            "low_52w": round(low_52w, 2),
            "high_52w": round(high_52w, 2),
            "pos_52w_pct": pos_pct,
            "ret_1m_pct": ret_1m,
            "ret_1y_pct": ret_1y,
            "sparkline": spark,
        }
    return out


def fetch_desk_dossier(admin_db: Database, desk_code: str, limit: int = 80) -> dict[str, Any] | None:
    """Full forensic accountability dossier for a single specialist desk.

    Returns desk mandate, track-record KPIs, token/model usage, and every call's
    verbatim evidence quotes, provenance status, SHA-256 receipt link, and
    mark-to-market directional performance.
    """
    from bfc.agents.prompts import DESK_MANDATES

    code = desk_code.strip().lower()
    with admin_db.connection() as conn:
        desk = conn.execute(
            """
            SELECT code, name, category, sector_filter, model_tier,
                   default_weight::float8 AS default_weight,
                   default_ttl_hrs, is_mandatory, enabled
            FROM desk_registry
            WHERE code = %s
            """,
            (code,),
        ).fetchone()
        if not desk:
            return None

        usage = conn.execute(
            """
            SELECT COUNT(*) AS model_turns,
                   COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                   COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                   ARRAY_AGG(DISTINCT tool_name) FILTER (WHERE tool_name IS NOT NULL) AS models_used
            FROM activity_log
            WHERE desk_code = %s AND kind = 'model_turn'
            """,
            (code,),
        ).fetchone()

        calls = conn.execute(
            """
            SELECT
                v.id AS verdict_id,
                v.exploration_id,
                v.node_id,
                v.company_id,
                c.ticker,
                c.name AS company_name,
                c.sector,
                v.stance,
                v.confidence::float8 AS confidence,
                v.horizon_days,
                v.liquidity_ok,
                v.invalidation_rule,
                v.summary,
                v.as_of_ts,
                v.valid_until,
                v.is_stale,
                n.verified_provenance,
                n.state AS node_state,
                COALESCE(n.payload -> 'evidence_quotes', '[]'::jsonb) AS evidence_quotes,
                COALESCE(n.payload ->> 'provenance_reason', '') AS provenance_reason,
                v.evidence_snapshot_id,
                es.source_vendor AS snapshot_vendor,
                es.snapshot_kind,
                es.sha256 AS snapshot_sha256,
                es.as_of_ts AS snapshot_ts,
                al.tool_name AS model_used,
                al.tool_output_sha256 AS response_sha256,
                al.input_tokens,
                al.output_tokens,
                b0.ts AS entry_bar_ts,
                b0.close::float8 AS entry_close,
                b_now.ts AS latest_bar_ts,
                b_now.close::float8 AS latest_close,
                CASE
                    WHEN b0.close > 0 AND b_now.close > 0 AND b_now.ts > b0.ts AND v.stance <> 0 THEN
                        ROUND((((b_now.close / b0.close) - 1.0) * 100.0 *
                               CASE WHEN v.stance > 0 THEN 1.0 ELSE -1.0 END)::NUMERIC, 2)::float8
                    ELSE NULL
                END AS dir_ret_pct
            FROM desk_verdicts v
            JOIN companies c ON c.id = v.company_id
            JOIN exploration_nodes n ON n.id = v.node_id
            LEFT JOIN evidence_snapshots es ON es.id = v.evidence_snapshot_id
            LEFT JOIN LATERAL (
                SELECT tool_name, tool_output_sha256, input_tokens, output_tokens
                FROM activity_log
                WHERE exploration_id = v.exploration_id
                  AND desk_code = v.desk_code
                  AND kind = 'model_turn'
                ORDER BY id DESC
                LIMIT 1
            ) al ON true
            LEFT JOIN LATERAL (
                SELECT ts, close FROM market_bars_1m
                WHERE company_id = v.company_id AND ts <= v.as_of_ts
                ORDER BY ts DESC LIMIT 1
            ) b0 ON true
            LEFT JOIN LATERAL (
                SELECT ts, close FROM market_bars_1m
                WHERE company_id = v.company_id
                ORDER BY ts DESC LIMIT 1
            ) b_now ON true
            WHERE v.desk_code = %s
            ORDER BY v.as_of_ts DESC, v.id DESC
            LIMIT %s
            """,
            (code, limit),
        ).fetchall()

    price_ctx_map = fetch_price_context_batch(admin_db, [r["company_id"] for r in calls])

    verdicts: list[dict[str, Any]] = []
    bull = bear = neut = verified = wins = losses = 0
    graded_rets: list[float] = []
    confs: list[float] = []

    for r in calls:
        item = dict(r)
        item["price_context"] = price_ctx_map.get(int(r["company_id"]))
        if item.get("evidence_snapshot_id"):
            item["evidence_snapshot_id"] = str(item["evidence_snapshot_id"])
        st = int(item["stance"])
        if st > 0:
            bull += 1
        elif st < 0:
            bear += 1
        else:
            neut += 1
        if item["verified_provenance"]:
            verified += 1
        confs.append(float(item["confidence"]))

        dret = item["dir_ret_pct"]
        if st == 0:
            item["outcome"] = "NEUTRAL"
        elif dret is None:
            item["outcome"] = "PENDING"
        elif dret > 0:
            item["outcome"] = "WIN"
            wins += 1
            graded_rets.append(float(dret))
        else:
            item["outcome"] = "LOSS"
            losses += 1
            graded_rets.append(float(dret))
        verdicts.append(item)

    total = len(verdicts)
    graded = wins + losses
    best_call = max((v for v in verdicts if v["dir_ret_pct"] is not None), key=lambda v: v["dir_ret_pct"], default=None)
    worst_call = min((v for v in verdicts if v["dir_ret_pct"] is not None), key=lambda v: v["dir_ret_pct"], default=None)

    return {
        "desk": dict(desk),
        "mandate": DESK_MANDATES.get(code, ""),
        "metrics": {
            "total_verdicts": total,
            "bull_calls": bull,
            "bear_calls": bear,
            "neutral_calls": neut,
            "avg_confidence": round(sum(confs) / total, 3) if total else None,
            "provenance_pct": round(100.0 * verified / total, 1) if total else None,
            "graded_calls": graded,
            "wins": wins,
            "losses": losses,
            "hit_rate_pct": round(100.0 * wins / graded, 1) if graded else None,
            "avg_dir_return_pct": round(sum(graded_rets) / graded, 2) if graded else None,
            "best_call": {"ticker": best_call["ticker"], "ret_pct": best_call["dir_ret_pct"]} if best_call else None,
            "worst_call": {"ticker": worst_call["ticker"], "ret_pct": worst_call["dir_ret_pct"]} if worst_call else None,
            "model_turns": int((usage or {}).get("model_turns") or 0),
            "total_input_tokens": int((usage or {}).get("total_input_tokens") or 0),
            "total_output_tokens": int((usage or {}).get("total_output_tokens") or 0),
            "models_used": list((usage or {}).get("models_used") or []),
        },
        "verdicts": verdicts,
    }


def fetch_evidence_snapshot(admin_db: Database, snapshot_id: UUID) -> dict[str, Any] | None:
    """Fetches a single immutable evidence receipt by UUID for forensic inspection."""
    with admin_db.connection() as conn:
        row = conn.execute(
            """
            SELECT es.id, es.company_id, c.ticker, c.name AS company_name,
                   es.source_vendor, es.snapshot_kind, es.as_of_ts, es.sha256,
                   es.payload, es.r2_uri, es.created_at
            FROM evidence_snapshots es
            LEFT JOIN companies c ON c.id = es.company_id
            WHERE es.id = %s
            """,
            (snapshot_id,),
        ).fetchone()
    if not row:
        return None
    out = dict(row)
    out["id"] = str(out["id"])
    return out


CATEGORY_LABELS: dict[str, str] = {
    "price_flow": "Price & Flow",
    "fundamental_credit": "Fundamentals & Credit",
    "derivatives_macro": "Options, Macro & Sentiment",
    "risk_critic": "Bear Critic & Risk",
    "domain_conditional": "Healthcare & Biotech",
}


def _compute_price_metrics_from_bars(bars: list[dict[str, Any]]) -> dict[str, float | None]:
    closes = [float(b["close"]) for b in bars if b.get("close") and float(b["close"]) > 0]
    if len(closes) < 5:
        return {
            "ret_1m": None,
            "ret_3m": None,
            "ret_1y": None,
            "vs_sma200": None,
            "from_52w_high": None,
            "vol_20d": None,
        }
    latest = closes[-1]

    def _ret(n: int) -> float | None:
        return round((latest / closes[-1 - n] - 1.0) * 100.0, 2) if len(closes) > n else None

    sma200 = sum(closes[-200:]) / len(closes[-200:]) if len(closes) >= 100 else None
    vs_sma200 = round((latest / sma200 - 1.0) * 100.0, 2) if sma200 else None
    high_52w = max(float(b["high"]) for b in bars[-252:] if b.get("high"))
    from_52w = round((latest / high_52w - 1.0) * 100.0, 2) if high_52w > 0 else None

    vol_20d = None
    sub = closes[-21:]
    if len(sub) >= 10:
        rs = [(sub[i] / sub[i - 1]) - 1.0 for i in range(1, len(sub))]
        mu = sum(rs) / len(rs)
        var = sum((x - mu) ** 2 for x in rs) / max(1, len(rs) - 1)
        vol_20d = round((var ** 0.5) * (252 ** 0.5) * 100.0, 1)

    return {
        "ret_1m": _ret(21),
        "ret_3m": _ret(63),
        "ret_1y": _ret(252),
        "vs_sma200": vs_sma200,
        "from_52w_high": from_52w,
        "vol_20d": vol_20d,
    }


def fetch_company_benchmarks(admin_db: Database, ticker: str) -> dict[str, Any] | None:
    """Computes Desk Category Conviction Scores (-100..+100) AND Quant Price Metrics
    for a ticker compared against its Peer Group, Sector ETF, and Market (SPY/Universe).
    """
    sym = ticker.strip().upper()
    with admin_db.connection() as conn:
        comp = conn.execute(
            "SELECT id, ticker, name, sector, industry FROM companies WHERE ticker = %s",
            (sym,),
        ).fetchone()
        if not comp:
            return None
        cid = comp["id"]

        # Resolve peer company_ids (from company_relations peer/competitor OR same sector) + primary sector ETF + SPY
        rel_rows = conn.execute(
            """
            SELECT r.rel, c2.id, c2.ticker
            FROM company_relations r
            JOIN companies c2 ON c2.id = r.dst_company_id
            WHERE r.src_company_id = %s
            ORDER BY r.confidence DESC
            """,
            (cid,),
        ).fetchall()
        peer_ids = list({r["id"] for r in rel_rows if r["rel"] in ("peer", "competitor")})
        peer_tickers = [r["ticker"] for r in rel_rows if r["rel"] in ("peer", "competitor")][:8]
        sector_etf_row = next((r for r in rel_rows if r["rel"] == "sector_etf"), None)
        spy_row = conn.execute("SELECT id, ticker FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()

        # Sector peer IDs (broader peer benchmark for desk category scores)
        sector_peer_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM companies WHERE sector = %s AND id <> %s AND NOT is_etf AND is_active",
                (comp["sector"], cid),
            ).fetchall()
        ]
        all_peer_ids_for_desks = list(set(peer_ids) | set(sector_peer_ids))

        # 1. Category conviction scores (-100 to +100): Ticker vs Peers vs Market Universe
        cat_rows = conn.execute(
            """
            WITH desk_scores AS (
                SELECT
                    fv.company_id,
                    dr.category,
                    fv.stance,
                    fv.confidence::float8 AS conf,
                    dr.default_weight::float8 AS w
                FROM v_latest_fresh_verdicts fv
                JOIN desk_registry dr ON dr.code = fv.desk_code
                WHERE dr.category <> 'structuring'
            ),
            per_company_cat AS (
                SELECT
                    company_id,
                    category,
                    COUNT(*) AS desk_count,
                    COUNT(*) FILTER (WHERE stance > 0) AS bull_count,
                    COUNT(*) FILTER (WHERE stance < 0) AS bear_count,
                    ROUND(
                        100.0 * COALESCE(
                            SUM((stance::float8 / 2.0) * conf * w)
                            / NULLIF(SUM(CASE WHEN stance = 0 AND conf < 0.35 THEN 0.0 ELSE conf * w END), 0.0),
                            0.0
                        )::NUMERIC,
                        1
                    )::float8 AS cat_score
                FROM desk_scores
                GROUP BY company_id, category
            )
            SELECT
                c.category,
                MAX(CASE WHEN c.company_id = %s THEN c.cat_score END) AS ticker_score,
                MAX(CASE WHEN c.company_id = %s THEN c.desk_count END) AS ticker_desks,
                MAX(CASE WHEN c.company_id = %s THEN c.bull_count END) AS ticker_bull,
                MAX(CASE WHEN c.company_id = %s THEN c.bear_count END) AS ticker_bear,
                ROUND(AVG(CASE WHEN c.company_id = ANY(%s) THEN c.cat_score END)::NUMERIC, 1)::float8 AS peer_avg,
                COUNT(*) FILTER (WHERE c.company_id = ANY(%s)) AS peer_n,
                ROUND(AVG(c.cat_score)::NUMERIC, 1)::float8 AS market_avg,
                COUNT(*) AS market_n
            FROM per_company_cat c
            GROUP BY c.category
            ORDER BY
                CASE c.category
                    WHEN 'price_flow' THEN 1
                    WHEN 'fundamental_credit' THEN 2
                    WHEN 'derivatives_macro' THEN 3
                    WHEN 'risk_critic' THEN 4
                    WHEN 'domain_conditional' THEN 5
                    ELSE 6
                END
            """,
            (cid, cid, cid, cid, all_peer_ids_for_desks or [-1], all_peer_ids_for_desks or [-1]),
        ).fetchall()

        category_scores: list[dict[str, Any]] = []
        for r in cat_rows:
            if r["ticker_score"] is None:
                continue
            ts = float(r["ticker_score"])
            pa = float(r["peer_avg"]) if r["peer_avg"] is not None else None
            ma = float(r["market_avg"]) if r["market_avg"] is not None else None
            category_scores.append(
                {
                    "category": r["category"],
                    "label": CATEGORY_LABELS.get(r["category"], r["category"]),
                    "ticker_score": ts,
                    "desks": int(r["ticker_desks"] or 0),
                    "bull": int(r["ticker_bull"] or 0),
                    "bear": int(r["ticker_bear"] or 0),
                    "peer_avg": pa,
                    "peer_n": int(r["peer_n"] or 0),
                    "vs_peers": round(ts - pa, 1) if pa is not None else None,
                    "market_avg": ma,
                    "market_n": int(r["market_n"] or 0),
                    "vs_market": round(ts - ma, 1) if ma is not None else None,
                }
            )

        # 2. Quantitative Price & Risk Benchmarks (Ticker vs Peer Group Avg vs Sector ETF vs SPY)
        bench_ids = [cid] + peer_ids[:8]
        if sector_etf_row:
            bench_ids.append(sector_etf_row["id"])
        if spy_row:
            bench_ids.append(spy_row["id"])
        bench_ids = list(dict.fromkeys(bench_ids))

        bar_rows = conn.execute(
            """
            SELECT company_id, ts::date AS d, high::float8 AS high, close::float8 AS close
            FROM market_bars_1m
            WHERE company_id = ANY(%s) AND ts >= now() - INTERVAL '420 days'
            ORDER BY company_id, ts ASC
            """,
            (bench_ids,),
        ).fetchall()

    by_cid: dict[int, list[dict[str, Any]]] = {}
    for b in bar_rows:
        by_cid.setdefault(b["company_id"], []).append(b)

    ticker_m = _compute_price_metrics_from_bars(by_cid.get(cid, []))
    etf_m = _compute_price_metrics_from_bars(by_cid.get(sector_etf_row["id"], [])) if sector_etf_row else None
    spy_m = _compute_price_metrics_from_bars(by_cid.get(spy_row["id"], [])) if spy_row else None

    peer_metric_list = [_compute_price_metrics_from_bars(by_cid.get(pid, [])) for pid in peer_ids[:8]]
    peer_avg_m: dict[str, float | None] = {}
    for k in ("ret_1m", "ret_3m", "ret_1y", "vs_sma200", "from_52w_high", "vol_20d"):
        vals = [pm[k] for pm in peer_metric_list if pm[k] is not None]
        peer_avg_m[k] = round(sum(vals) / len(vals), 2) if vals else None

    return {
        "ticker": sym,
        "sector": comp["sector"],
        "peer_tickers": peer_tickers,
        "sector_etf": sector_etf_row["ticker"] if sector_etf_row else None,
        "category_scores": category_scores,
        "quant_benchmarks": {
            "ticker": ticker_m,
            "peers_avg": peer_avg_m,
            "sector_etf": etf_m,
            "market_spy": spy_m,
        },
    }


def classify_market_stance(net_score_100: float) -> str:
    """Maps a -100..+100 desk net conviction score into a crisp executive stance label."""
    if net_score_100 >= 35.0:
        return "BULLISH"
    if net_score_100 >= 12.0:
        return "LEAN BULL"
    if net_score_100 <= -35.0:
        return "BEARISH"
    if net_score_100 <= -12.0:
        return "LEAN BEAR"
    return "MIXED"


def _concise_sentence(text: str, max_len: int = 155) -> str:
    """Extracts the first clean sentence, clipped gracefully for executive card scanning."""
    import re

    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return ""
    m = re.match(r"^(.+?[.!?])(\s|$)", clean)
    sent = m.group(1).strip() if m else clean
    if len(sent) > max_len:
        sent = sent[: max_len - 1].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    return sent


def build_desk_market_rationale(
    *,
    desk_code: str,
    stance_label: str,
    total_calls: int,
    bull_pct: float,
    bear_pct: float,
    avg_conf: float,
    strongest_sector: tuple[str, float] | None,
    weakest_sector: tuple[str, float] | None,
    macro_metrics: dict[str, dict[str, Any]],
) -> str:
    """Builds a concise 1–2 sentence plain-English market rationale grounded strictly in live data."""
    if total_calls == 0:
        return "No fresh universe verdicts recorded yet for this desk."

    posture_map = {
        "BULLISH": f"Firmly bullish across {total_calls} stocks ({bull_pct:.0f}% bull vs. {bear_pct:.0f}% bear, avg conf {avg_conf:.2f}).",
        "LEAN BULL": f"Constructive bias across {total_calls} stocks ({bull_pct:.0f}% bull vs. {bear_pct:.0f}% bear, avg conf {avg_conf:.2f}).",
        "MIXED": f"Selectively split across {total_calls} stocks ({bull_pct:.0f}% bull / {bear_pct:.0f}% bear, avg conf {avg_conf:.2f}) — stock selection dominates over broad beta.",
        "LEAN BEAR": f"Cautious / defensive tilt across {total_calls} stocks ({bear_pct:.0f}% bear vs. {bull_pct:.0f}% bull, avg conf {avg_conf:.2f}).",
        "BEARISH": f"Broadly bearish across {total_calls} stocks ({bear_pct:.0f}% bear vs. {bull_pct:.0f}% bull, avg conf {avg_conf:.2f}).",
    }
    parts = [posture_map.get(stance_label, posture_map["MIXED"])]

    # Enrich Macro & Fixed Income desks with live FRED regime readings
    if desk_code == "macro_rates" and macro_metrics:
        d10 = macro_metrics.get("DGS10", {}).get("value")
        curve = macro_metrics.get("T10Y2Y", {}).get("value")
        vix = macro_metrics.get("VIXCLS", {}).get("value")
        bits = []
        if d10 is not None:
            bits.append(f"10Y at {d10:.2f}%")
        if curve is not None:
            bits.append(f"10Y-2Y curve {curve:+.2f}%")
        if vix is not None:
            bits.append(f"VIX {vix:.1f}")
        if bits:
            parts.append("Live macro tape: " + ", ".join(bits) + ".")
    elif desk_code == "fixed_income" and macro_metrics:
        ig = macro_metrics.get("BAMLC0A0CM", {}).get("value")
        hy = macro_metrics.get("BAMLH0A0HYM2", {}).get("value")
        bits = []
        if ig is not None:
            bits.append(f"IG OAS {ig:.2f}%")
        if hy is not None:
            bits.append(f"HY OAS {hy:.2f}%")
        if bits:
            parts.append("Credit spreads: " + ", ".join(bits) + ".")
    elif strongest_sector and weakest_sector and strongest_sector[0] != weakest_sector[0]:
        parts.append(
            f"Relative strength in {strongest_sector[0]} ({strongest_sector[1]:+.0f}); "
            f"heaviest drag in {weakest_sector[0]} ({weakest_sector[1]:+.0f})."
        )
    elif weakest_sector and stance_label in ("BEARISH", "LEAN BEAR"):
        parts.append(f"Concentration of bearish signals in {weakest_sector[0]} ({weakest_sector[1]:+.0f}).")
    elif strongest_sector and stance_label in ("BULLISH", "LEAN BULL"):
        parts.append(f"Strongest alignment in {strongest_sector[0]} ({strongest_sector[1]:+.0f}).")

    return " ".join(parts)


def classify_horizon_bucket(horizon_days: float | None) -> tuple[str, str]:
    """Maps a desk's typical call horizon (days) into Short-Term, Medium-Term, or Long-Term."""
    if horizon_days is None:
        return "medium", "Medium-Term (46–90D)"
    d = float(horizon_days)
    if d <= 45.0:
        return "short", "Short-Term (≤45D)"
    if d <= 90.0:
        return "medium", "Medium-Term (46–90D)"
    return "long", "Long-Term (>90D)"


def _stance_bucket_3(net_score_100: float) -> str:
    if net_score_100 >= 12.0:
        return "bullish"
    if net_score_100 <= -12.0:
        return "bearish"
    return "mixed"


def summarize_desk_flip_history(
    daily_points: list[dict[str, Any]],
    ticker_transitions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarizes a desk's historical regime flips, active streak, and stock-level churn rate.

    `daily_points` must be ordered chronologically ascending (`date` ASC) with `net_score` (-100..+100).
    """
    timeline: list[dict[str, Any]] = []
    for pt in daily_points[-30:]:
        sc = round(float(pt.get("net_score") or 0.0), 1)
        bucket = _stance_bucket_3(sc)
        timeline.append(
            {
                "date": str(pt["date"]),
                "net_score": sc,
                "stance_bucket": bucket,
                "stance_label": classify_market_stance(sc),
                "calls": int(pt.get("calls") or 0),
            }
        )

    desk_flips = 0
    last_flip: dict[str, Any] | None = None
    for i in range(1, len(timeline)):
        prev_b = timeline[i - 1]["stance_bucket"]
        cur_b = timeline[i]["stance_bucket"]
        if cur_b != prev_b:
            desk_flips += 1
            last_flip = {"date": timeline[i]["date"], "from": prev_b, "to": cur_b}

    streak_days = 0
    streak_stance: str | None = None
    if timeline:
        streak_stance = timeline[-1]["stance_bucket"]
        for pt in reversed(timeline):
            if pt["stance_bucket"] == streak_stance:
                streak_days += 1
            else:
                break

    tt = ticker_transitions or {}
    pairs = int(tt.get("pairs") or 0)
    pol_flips = int(tt.get("polarity_flips") or 0)
    stance_chgs = int(tt.get("stance_changes") or 0)
    pol_pct = round(100.0 * pol_flips / pairs, 1) if pairs > 0 else None
    chg_pct = round(100.0 * stance_chgs / pairs, 1) if pairs > 0 else None

    turnover_label = "Building History"
    if pol_pct is not None and pairs >= 10:
        if pol_pct >= 28.0:
            turnover_label = "Fast-Flipping"
        elif pol_pct >= 14.0:
            turnover_label = "Moderate"
        else:
            turnover_label = "Steady"

    return {
        "days_tracked": len(timeline),
        "desk_flips": desk_flips,
        "current_streak_days": streak_days,
        "current_streak_stance": streak_stance,
        "last_flip": last_flip,
        "ticker_pairs": pairs,
        "ticker_polarity_flip_pct": pol_pct,
        "ticker_stance_change_pct": chg_pct,
        "turnover_label": turnover_label,
        "daily_timeline": timeline,
    }


def fetch_desks_market_views(admin_db: Database) -> dict[str, Any]:
    """Synthesizes a concise, executive 1-page Market View across all specialist desks ($0 LLM)."""
    with admin_db.connection() as conn:
        desks = conn.execute(
            """
            SELECT code, name, category, model_tier,
                   default_weight::float8 AS default_weight,
                   sector_filter, is_mandatory
            FROM desk_registry
            WHERE enabled = true AND category <> 'structuring'
            ORDER BY
                CASE category
                    WHEN 'derivatives_macro' THEN 1
                    WHEN 'price_flow' THEN 2
                    WHEN 'fundamental_credit' THEN 3
                    WHEN 'risk_critic' THEN 4
                    WHEN 'domain_conditional' THEN 5
                    ELSE 6
                END,
                name ASC
            """
        ).fetchall()

        verdicts = conn.execute(
            """
            SELECT
                fv.desk_code,
                fv.company_id,
                c.ticker,
                c.name AS company_name,
                COALESCE(c.sector, 'Unknown') AS sector,
                fv.stance,
                COALESCE(fv.raw_confidence, fv.confidence)::float8 AS confidence,
                COALESCE(fv.horizon_days, 30) AS horizon_days,
                fv.summary,
                fv.invalidation_rule,
                fv.as_of_ts,
                COALESCE(n.verified_provenance, false) AS verified_provenance
            FROM v_latest_fresh_verdicts fv
            JOIN companies c ON c.id = fv.company_id
            LEFT JOIN exploration_nodes n ON n.id = fv.node_id
            WHERE c.is_active AND NOT c.is_etf
            """
        ).fetchall()

        # Historical daily desk regime trajectory (last 45 days, symmetric intensity)
        daily_hist_rows = conn.execute(
            """
            SELECT
                dv.desk_code,
                dv.as_of_ts::date AS dt,
                COUNT(*) AS calls,
                ROUND(
                    (
                        100.0 * COALESCE(
                            SUM(
                                (CASE dv.stance WHEN 2 THEN 1.0 WHEN 1 THEN 0.78 WHEN -1 THEN -0.78 WHEN -2 THEN -1.0 ELSE 0.0 END)
                                * COALESCE(dv.raw_confidence, dv.confidence)::float8
                            ) / NULLIF(
                                SUM(CASE WHEN dv.stance = 0 AND COALESCE(dv.raw_confidence, dv.confidence) < 0.35 THEN 0.0 ELSE COALESCE(dv.raw_confidence, dv.confidence)::float8 END),
                                0.0
                            ),
                            0.0
                        )
                    )::numeric,
                    1
                )::float8 AS net_score
            FROM desk_verdicts dv
            JOIN companies c ON c.id = dv.company_id
            WHERE dv.as_of_ts >= now() - INTERVAL '45 days'
              AND c.is_active AND NOT c.is_etf
            GROUP BY dv.desk_code, dv.as_of_ts::date
            HAVING COUNT(*) >= 5
            ORDER BY dv.desk_code, dv.as_of_ts::date ASC
            """
        ).fetchall()

        # Stock-level flip frequency across consecutive evaluations (last 90 days)
        turnover_rows = conn.execute(
            """
            WITH seq AS (
                SELECT
                    desk_code,
                    company_id,
                    stance,
                    LAG(stance) OVER (PARTITION BY desk_code, company_id ORDER BY as_of_ts ASC, id ASC) AS prev_stance
                FROM desk_verdicts
                WHERE as_of_ts >= now() - INTERVAL '90 days'
            )
            SELECT
                desk_code,
                COUNT(*) AS pairs,
                COUNT(*) FILTER (WHERE prev_stance * stance < 0) AS polarity_flips,
                COUNT(*) FILTER (WHERE prev_stance <> stance) AS stance_changes
            FROM seq
            WHERE prev_stance IS NOT NULL
            GROUP BY desk_code
            """
        ).fetchall()

        fred_row = conn.execute(
            """
            SELECT as_of_ts, payload
            FROM evidence_snapshots
            WHERE source_vendor = 'fred' AND snapshot_kind = 'macro_credit'
            ORDER BY as_of_ts DESC
            LIMIT 1
            """
        ).fetchone()

    # Extract concise FRED macro metrics
    macro_metrics: dict[str, dict[str, Any]] = {}
    if fred_row and isinstance(fred_row["payload"], dict):
        for sid, info in fred_row["payload"].items():
            if not isinstance(info, dict):
                continue
            lat = info.get("latest") or {}
            if lat.get("value") is not None:
                macro_metrics[sid] = {
                    "label": info.get("label", sid),
                    "value": round(float(lat["value"]), 2),
                    "date": lat.get("date"),
                    "delta_20d": round(float(info["delta_20d"]), 2) if info.get("delta_20d") is not None else None,
                    "percentile_5y": info.get("percentile_5y"),
                }

    by_desk: dict[str, list[dict[str, Any]]] = {}
    all_company_ids: set[int] = set()
    for v in verdicts:
        by_desk.setdefault(str(v["desk_code"]), []).append(dict(v))
        all_company_ids.add(int(v["company_id"]))

    hist_by_desk: dict[str, list[dict[str, Any]]] = {}
    for hr in daily_hist_rows:
        hist_by_desk.setdefault(str(hr["desk_code"]), []).append(
            {"date": str(hr["dt"]), "calls": int(hr["calls"]), "net_score": float(hr["net_score"] or 0.0)}
        )
    turn_by_desk: dict[str, dict[str, Any]] = {str(tr["desk_code"]): dict(tr) for tr in turnover_rows}

    def _sym_int(st: int) -> float:
        return 1.0 if st >= 2 else (0.78 if st == 1 else (-0.78 if st == -1 else (-1.0 if st <= -2 else 0.0)))

    desk_views: list[dict[str, Any]] = []
    all_scores_weighted: list[tuple[float, float]] = []
    horizon_weighted: dict[str, list[tuple[float, float]]] = {"short": [], "medium": [], "long": []}

    for d in desks:
        code = str(d["code"])
        rows = by_desk.get(code, [])
        total = len(rows)
        bull = sum(1 for r in rows if int(r["stance"]) > 0)
        bear = sum(1 for r in rows if int(r["stance"]) < 0)
        neut = total - bull - bear

        num = sum(_sym_int(int(r["stance"])) * float(r["confidence"]) for r in rows)
        den = sum(
            0.0 if (int(r["stance"]) == 0 and float(r["confidence"]) < 0.35) else float(r["confidence"])
            for r in rows
        )
        net_score = round(100.0 * (num / den), 1) if den > 0 else 0.0
        avg_conf = round(sum(float(r["confidence"]) for r in rows) / total, 2) if total else 0.0
        bull_pct = round(100.0 * bull / total, 1) if total else 0.0
        bear_pct = round(100.0 * bear / total, 1) if total else 0.0
        neut_pct = round(max(0.0, 100.0 - bull_pct - bear_pct), 1) if total else 0.0
        stance_label = classify_market_stance(net_score) if total else "NO DATA"

        horizons = sorted(int(r.get("horizon_days") or 30) for r in rows)
        avg_horizon = round(sum(horizons) / len(horizons)) if horizons else None
        med_horizon = horizons[len(horizons) // 2] if horizons else None
        h_bucket, h_label = classify_horizon_bucket(avg_horizon if avg_horizon is not None else med_horizon)
        hist_summary = summarize_desk_flip_history(hist_by_desk.get(code, []), turn_by_desk.get(code))

        if total:
            w_val = float(d["default_weight"] or 1.0)
            all_scores_weighted.append((net_score, w_val))
            if code != "bear_critic":
                horizon_weighted[h_bucket].append((net_score, w_val))

        # Per-sector tilt (for sectors with >= 2 calls on this desk)
        sec_buckets: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            sec_buckets.setdefault(r["sector"], []).append(r)
        sec_scores: list[tuple[str, float, int]] = []
        for sec, srows in sec_buckets.items():
            if len(srows) < 2 or not sec or str(sec).strip().lower() == "unknown":
                continue
            s_num = sum((int(r["stance"]) / 2.0) * float(r["confidence"]) for r in srows)
            s_den = sum(float(r["confidence"]) for r in srows) or 1.0
            sec_scores.append((sec, round(100.0 * s_num / s_den, 1), len(srows)))
        sec_scores.sort(key=lambda x: x[1], reverse=True)
        strongest_sec = (sec_scores[0][0], sec_scores[0][1]) if sec_scores else None
        weakest_sec = (sec_scores[-1][0], sec_scores[-1][1]) if sec_scores else None

        # Top bullish & bearish conviction calls (prefer verified provenance)
        bull_rows = sorted(
            [r for r in rows if int(r["stance"]) > 0],
            key=lambda r: (bool(r["verified_provenance"]), int(r["stance"]) * float(r["confidence"]), str(r["as_of_ts"])),
            reverse=True,
        )
        bear_rows = sorted(
            [r for r in rows if int(r["stance"]) < 0],
            key=lambda r: (bool(r["verified_provenance"]), abs(int(r["stance"])) * float(r["confidence"]), str(r["as_of_ts"])),
            reverse=True,
        )

        takeaways: list[dict[str, Any]] = []
        dominant_pool = bear_rows if net_score < 0 else bull_rows
        counter_pool = bull_rows if net_score < 0 else bear_rows
        if dominant_pool:
            lead = dominant_pool[0]
            takeaways.append(
                {
                    "ticker": lead["ticker"],
                    "direction": "bullish" if int(lead["stance"]) > 0 else "bearish",
                    "text": _concise_sentence(lead["summary"]),
                }
            )
        if counter_pool:
            opp = counter_pool[0]
            takeaways.append(
                {
                    "ticker": opp["ticker"],
                    "direction": "bullish" if int(opp["stance"]) > 0 else "bearish",
                    "text": _concise_sentence(opp["summary"]),
                }
            )
        elif len(dominant_pool) > 1:
            second = dominant_pool[1]
            takeaways.append(
                {
                    "ticker": second["ticker"],
                    "direction": "bullish" if int(second["stance"]) > 0 else "bearish",
                    "text": _concise_sentence(second["summary"]),
                }
            )

        rationale = build_desk_market_rationale(
            desk_code=code,
            stance_label=stance_label,
            total_calls=total,
            bull_pct=bull_pct,
            bear_pct=bear_pct,
            avg_conf=avg_conf,
            strongest_sector=strongest_sec,
            weakest_sector=weakest_sec,
            macro_metrics=macro_metrics,
        )

        is_crypto_desk = code.startswith("crypto_") or str(d.get("sector_filter") or "").lower() == "crypto"
        cat_label = "Crypto & Digital Assets" if is_crypto_desk else CATEGORY_LABELS.get(d["category"], d["category"])
        desk_views.append(
            {
                "desk_code": code,
                "desk_name": d["name"],
                "category": "crypto" if is_crypto_desk else d["category"],
                "category_label": cat_label,
                "is_biotech_only": bool(d["sector_filter"]) and not is_crypto_desk,
                "is_crypto_only": is_crypto_desk,
                "is_mandatory": bool(d["is_mandatory"]),
                "stance_label": stance_label,
                "net_score": net_score,
                "total_calls": total,
                "bull_calls": bull,
                "bear_calls": bear,
                "neutral_calls": neut,
                "bull_pct": bull_pct,
                "bear_pct": bear_pct,
                "neutral_pct": neut_pct,
                "avg_confidence": avg_conf,
                "avg_horizon_days": avg_horizon,
                "median_horizon_days": med_horizon,
                "horizon_bucket": h_bucket,
                "horizon_label": h_label,
                "history": hist_summary,
                "strongest_sector": {"sector": strongest_sec[0], "score": strongest_sec[1]} if strongest_sec else None,
                "weakest_sector": {"sector": weakest_sec[0], "score": weakest_sec[1]} if weakest_sec else None,
                "rationale": rationale,
                "takeaways": takeaways,
                "top_bulls": [
                    {"ticker": r["ticker"], "stance": int(r["stance"]), "confidence": round(float(r["confidence"]), 2)}
                    for r in bull_rows[:3]
                ],
                "top_bears": [
                    {"ticker": r["ticker"], "stance": int(r["stance"]), "confidence": round(float(r["confidence"]), 2)}
                    for r in bear_rows[:3]
                ],
            }
        )

    # Committee-wide rollup
    w_sum = sum(w for _, w in all_scores_weighted) or 1.0
    committee_score = round(sum(s * w for s, w in all_scores_weighted) / w_sum, 1) if all_scores_weighted else 0.0
    committee_stance = classify_market_stance(committee_score) if all_scores_weighted else "NO DATA"
    desks_bull = sum(1 for dv in desk_views if dv["stance_label"] in ("BULLISH", "LEAN BULL"))
    desks_bear = sum(1 for dv in desk_views if dv["stance_label"] in ("BEARISH", "LEAN BEAR"))
    desks_mixed = sum(1 for dv in desk_views if dv["stance_label"] == "MIXED")

    # Short-Term vs Medium-Term vs Long-Term Horizon Rollup
    horizon_breakdown: dict[str, dict[str, Any]] = {}
    for hk, hlbl in (("short", "Short-Term (≤45D)"), ("medium", "Medium-Term (46–90D)"), ("long", "Long-Term (>90D)")):
        pts = horizon_weighted[hk]
        if pts:
            hw_sum = sum(w for _, w in pts) or 1.0
            hsc = round(sum(s * w for s, w in pts) / hw_sum, 1)
            hst = classify_market_stance(hsc)
        else:
            hsc = 0.0
            hst = "NO DATA"
        horizon_breakdown[hk] = {"label": hlbl, "desks": len(pts), "net_score": hsc, "stance": hst}

    sh_sc = horizon_breakdown["short"]["net_score"]
    lg_sc = horizon_breakdown["long"]["net_score"]
    if horizon_breakdown["short"]["desks"] and horizon_breakdown["long"]["desks"]:
        if sh_sc <= -12.0 and lg_sc >= 12.0:
            divergence_note = "Tactical pullback inside constructive long-term setup (Short-Term Bearish vs. Long-Term Bullish)."
        elif sh_sc >= 12.0 and lg_sc <= -12.0:
            divergence_note = "Short-term rally fighting structural headwinds (Short-Term Bullish vs. Long-Term Bearish)."
        elif abs(sh_sc - lg_sc) >= 25.0:
            divergence_note = f"Notable horizon gap ({sh_sc:+.0f} Short-Term vs. {lg_sc:+.0f} Long-Term) — watch whether price or fundamentals lead."
        else:
            divergence_note = f"Short-Term ({horizon_breakdown['short']['stance']}) and Long-Term ({horizon_breakdown['long']['stance']}) horizons are broadly aligned."
    else:
        divergence_note = None

    return {
        "summary": {
            "committee_score": committee_score,
            "committee_stance": committee_stance,
            "desks_total": len(desk_views),
            "desks_bullish": desks_bull,
            "desks_mixed": desks_mixed,
            "desks_bearish": desks_bear,
            "stocks_covered": len(all_company_ids),
            "total_fresh_verdicts": len(verdicts),
            "macro_as_of": str(fred_row["as_of_ts"])[:10] if fred_row else None,
            "horizon_breakdown": horizon_breakdown,
            "horizon_divergence_note": divergence_note,
        },
        "macro": macro_metrics,
        "desks": desk_views,
    }


def fetch_integrity_scorecard(db: Database) -> dict[str, Any]:
    """Computes the 5-number Truth & Integrity Strip purely from existing production tables."""
    from datetime import date as _date

    today = _date.today()
    with db.connection() as conn:
        # 1. Pipeline & Data Freshness
        spy_r = conn.execute(
            """
            SELECT MAX(b.ts)::date AS d
            FROM market_bars_1m b
            JOIN companies c ON c.id = b.company_id
            WHERE c.ticker = 'SPY'
            """
        ).fetchone()
        mac_r = conn.execute("SELECT MAX(obs_date) AS d FROM macro_regime_daily").fetchone()
        last_job = conn.execute(
            "SELECT job_name, status, duration_s::float8 AS duration_s, finished_at FROM job_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()

        spy_d = spy_r["d"] if spy_r else None
        mac_d = mac_r["d"] if mac_r else None
        spy_age = (today - spy_d).days if spy_d else 999
        mac_age = (today - mac_d).days if mac_d else 999

        # 2. Provenance Pass Rate (active enabled desks)
        prov_r = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE COALESCE(dv.verified_provenance, TRUE)) AS verified_cnt
            FROM desk_verdicts dv
            JOIN desk_registry dr ON dr.code = dv.desk_code AND dr.enabled = TRUE
            WHERE NOT dv.is_stale AND dv.valid_until > now()
            """
        ).fetchone()
        prov_total = int(prov_r["total"] or 0) if prov_r else 0
        prov_ver = int(prov_r["verified_cnt"] or 0) if prov_r else 0
        prov_pct = round(100.0 * prov_ver / prov_total, 1) if prov_total > 0 else 0.0

        # 3. Accounting & Broker Integrity
        pos_r = conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'open') AS open_cnt,
                   COUNT(*) FILTER (WHERE status = 'closed') AS closed_cnt,
                   COUNT(*) FILTER (WHERE status = 'open' AND COALESCE(stale_mark, FALSE)) AS stale_cnt
            FROM model_portfolio_positions
            """
        ).fetchone()
        rej_r = conn.execute(
            """
            SELECT COUNT(*) AS rej_7d
            FROM broker_orders
            WHERE status = 'rejected' AND created_at >= now() - INTERVAL '7 days'
            """
        ).fetchone()

        # 4. Out-of-Sample Matured Excess Return vs SPY (from latest calibration snapshots)
        cal_rows = conn.execute(
            """
            SELECT DISTINCT ON (s.desk_code)
                   s.desk_code, s.resolved_count, s.hit_rate::float8 AS hit_rate,
                   s.avg_dir_return_pct::float8 AS avg_ret, s.info_coefficient::float8 AS ic,
                   s.status
            FROM desk_calibration_snapshots s
            JOIN desk_registry dr ON dr.code = s.desk_code AND dr.enabled = TRUE
            ORDER BY s.desk_code, s.computed_at DESC
            """
        ).fetchall()
        matured_n = sum(int(r["resolved_count"] or 0) for r in cal_rows)
        valid_hrs = [float(r["hit_rate"]) for r in cal_rows if r["hit_rate"] is not None and int(r["resolved_count"] or 0) > 0]
        valid_rets = [float(r["avg_ret"]) for r in cal_rows if r["avg_ret"] is not None and int(r["resolved_count"] or 0) > 0]

        # 5. Live LLM Books vs $0 Baseline Momentum Control
        nav_rows = conn.execute(
            """
            SELECT DISTINCT ON (mp.code)
                   mp.code, mp.name, h.total_return_pct::float8 AS ret_pct, h.nav_usd::float8 AS nav_usd
            FROM model_portfolios mp
            LEFT JOIN model_portfolio_nav_history h ON h.portfolio_id = mp.id
            WHERE mp.is_active = TRUE
            ORDER BY mp.code, h.snap_date DESC
            """
        ).fetchall()
        ctrl_ret = None
        llm_rets: list[float] = []
        for nr in nav_rows:
            rv = float(nr["ret_pct"]) if nr["ret_pct"] is not None else 0.0
            if nr["code"] == "baseline_momentum":
                ctrl_ret = round(rv, 2)
            else:
                llm_rets.append(rv)
        avg_llm_ret = round(sum(llm_rets) / len(llm_rets), 2) if llm_rets else 0.0
        spread_vs_ctrl = round(avg_llm_ret - ctrl_ret, 2) if ctrl_ret is not None else None

    return {
        "freshness": {
            "fresh": spy_age <= 4 and mac_age <= 7,
            "spy_date": str(spy_d) if spy_d else None,
            "spy_age_days": spy_age,
            "macro_date": str(mac_d) if mac_d else None,
            "last_job_name": last_job["job_name"] if last_job else None,
            "last_job_status": last_job["status"] if last_job else "none",
            "last_job_duration_s": last_job["duration_s"] if last_job else None,
        },
        "provenance": {
            "verified_pct": prov_pct,
            "verified_count": prov_ver,
            "total_fresh": prov_total,
            "unverified_excluded": prov_total - prov_ver,
        },
        "accounting": {
            "open_positions": int(pos_r["open_cnt"] or 0) if pos_r else 0,
            "closed_trades": int(pos_r["closed_cnt"] or 0) if pos_r else 0,
            "stale_marks": int(pos_r["stale_cnt"] or 0) if pos_r else 0,
            "rejected_orders_7d": int(rej_r["rej_7d"] or 0) if rej_r else 0,
        },
        "matured_edge": {
            "matured_draws": matured_n,
            "avg_hit_rate_pct": round((sum(valid_hrs) / len(valid_hrs)) * 100.0, 1) if valid_hrs else None,
            "avg_excess_ret_pct": round(sum(valid_rets) / len(valid_rets), 2) if valid_rets else None,
        },
        "control_vs_llm": {
            "avg_llm_return_pct": avg_llm_ret,
            "baseline_momentum_return_pct": ctrl_ret,
            "llm_minus_control_pct": spread_vs_ctrl,
        },
    }
