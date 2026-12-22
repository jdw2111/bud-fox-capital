"""Interactive Options Trade Lab & Custom Multi-Leg Spread Builder ($0 LLM).

Powers the Trade Lab workbench across all ~500 optionable symbols:
  - Loads live options chains grouped by expiry with bid/ask/mid/IV/OI & ATM implied move %
  - Computes exact expiration payoff curves, max risk, max reward, R:R, breakevens & sizing
    for ANY 1-leg, 2-leg vertical spread, or 4-leg Iron Condor / Strangle strategy
  - Routes custom spreads straight to Alpaca Paper Account #1, #2, or #3 via Level-3 `mleg`
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Any, Mapping, Sequence

import httpx

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.alpaca import AlpacaAccountRouter, format_occ_option_symbol
from bfc.ops.ibkr import format_order_ref, get_broker_settings
from bfc.ops.options_vol_history import bs_greeks, bs_price, solve_bs_implied_vol

log = logging.getLogger("bfc.ops.tradelab")
_LONG_DATED_FETCH_COOLDOWN: dict[str, float] = {}
_LONG_DATED_COOLDOWN_SEC = 1800.0


def _parse_iso_date(val: Any) -> date | None:
    s = str(val or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _horizon_tag(dte: int) -> str:
    if dte < 21:
        return "Near"
    if dte < 70:
        return "Swing"
    if dte < 145:
        return "Quarterly"
    if dte < 255:
        return "6M"
    return "LEAPS"


def compute_custom_strategy_payoff(
    spot_px: float,
    legs: Sequence[Mapping[str, Any]],
    *,
    account_nav_usd: float = 100000.0,
    risk_pct: float = 2.0,
    rf_rate: float = 0.045,
) -> dict[str, Any]:
    """Computes P&L curve (supporting both same-expiry & multi-expiry diagonals/calendars via BS), Greeks, carry & sizing."""
    if not legs:
        raise ValueError("Provide at least 1 option leg.")
    spot = max(0.01, float(spot_px or 0.0))
    today_d = date.today()

    norm_legs: list[dict[str, Any]] = []
    net_debit = 0.0
    strikes: list[float] = []
    parsed_expiries: list[date] = []

    for raw in legs:
        side = str(raw.get("side") or "BUY").upper()
        right = "C" if str(raw.get("right") or "C").upper().startswith("C") else "P"
        strike = float(raw.get("strike") or 0.0)
        mid = max(0.01, float(raw.get("mid") or 0.0))
        ratio = max(1, int(raw.get("ratio") or 1))
        if strike <= 0:
            raise ValueError(f"Invalid strike: {strike}")
        exp_str = str(raw.get("expiry") or "")
        exp_d = _parse_iso_date(exp_str)
        dte = max(1, (exp_d - today_d).days) if exp_d else 30
        if exp_d:
            parsed_expiries.append(exp_d)

        # Resolve per-leg IV (accept % like 45.0 or decimal like 0.45, or invert from mid)
        raw_iv = raw.get("iv")
        iv_dec: float | None = None
        if raw_iv is not None:
            try:
                v = float(raw_iv)
                if v > 3.5:
                    v = v / 100.0
                if 0.03 <= v <= 3.5:
                    iv_dec = v
            except (TypeError, ValueError):
                pass
        if iv_dec is None:
            iv_dec = solve_bs_implied_vol(mid, spot, strike, dte / 365.0, rf_rate, right) or 0.38

        g = bs_greeks(spot, strike, dte / 365.0, rf_rate, iv_dec, right)
        strikes.append(strike)
        net_debit += (mid * ratio) if side == "BUY" else -(mid * ratio)
        norm_legs.append(
            {
                "side": side,
                "right": right,
                "strike": strike,
                "expiry": exp_str,
                "exp_date": exp_d,
                "dte": dte,
                "mid": round(mid, 4),
                "iv": round(iv_dec * 100.0, 1),
                "_iv_dec": iv_dec,
                "ratio": ratio,
                "delta": round(g["delta"], 3),
                "gamma": round(g["gamma"], 5),
                "theta": round(g["theta_per_day"], 4),
                "vega": round(g["vega_per_1pct"], 4),
            }
        )

    net_debit = round(net_debit, 4)
    unique_exps = sorted(set(parsed_expiries))
    is_multi_expiry = len(unique_exps) > 1
    eval_exp_d = unique_exps[0] if unique_exps else None
    front_dte = max(1, (unique_exps[0] - today_d).days) if unique_exps else None
    back_dte = max(1, (unique_exps[-1] - today_d).days) if unique_exps else None

    def _pnl_at(px: float) -> float:
        val_sum = 0.0
        for l in norm_legs:
            if is_multi_expiry and eval_exp_d and l["exp_date"] and l["exp_date"] > eval_exp_d:
                rem_days = max(1, (l["exp_date"] - eval_exp_d).days)
                val = bs_price(px, l["strike"], rem_days / 365.0, rf_rate, l["_iv_dec"], l["right"])
            else:
                val = max(0.0, px - l["strike"]) if l["right"] == "C" else max(0.0, l["strike"] - px)
            val_sum += (val * l["ratio"]) if l["side"] == "BUY" else -(val * l["ratio"])
        return val_sum - net_debit

    lo_s = min(strikes + [spot])
    hi_s = max(strikes + [spot])
    span = max(hi_s - lo_s, spot * (0.25 if (back_dte and back_dte >= 120) else 0.12))
    x_min = max(0.5, lo_s - span * 0.65)
    x_max = hi_s + span * 0.65

    # Include exact strikes & dense grid so hockey-stick corners and breakevens are razor-sharp
    grid_pts = sorted({round(x_min + (x_max - x_min) * i / 48.0, 2) for i in range(49)} | set(strikes) | {round(spot, 2)})
    curve = [{"px": px, "pnl": round(_pnl_at(px), 3)} for px in grid_pts]

    # Exact linear-interpolation breakevens
    breakevens: list[float] = []
    for i in range(len(curve) - 1):
        y1, y2 = curve[i]["pnl"], curve[i + 1]["pnl"]
        x1, x2 = curve[i]["px"], curve[i + 1]["px"]
        if y1 == 0:
            breakevens.append(round(x1, 2))
        elif (y1 < 0 < y2) or (y1 > 0 > y2):
            be = x1 + (0.0 - y1) * (x2 - x1) / (y2 - y1)
            breakevens.append(round(be, 2))
    breakevens = sorted({round(b, 2) for b in breakevens})

    # Check boundedness at extreme tails (0.01 and spot * 3)
    sample_pnls = [c["pnl"] for c in curve] + [_pnl_at(0.01), _pnl_at(max(hi_s * 2.5, spot * 3.0))]
    min_pnl = round(min(sample_pnls), 2)
    max_pnl = round(max(sample_pnls), 2)

    # Net call slope above highest strike detects unlimited upside/downside
    net_call_qty = sum(l["ratio"] if l["side"] == "BUY" else -l["ratio"] for l in norm_legs if l["right"] == "C")
    unlimited_profit = (net_call_qty > 0) and not is_multi_expiry
    unlimited_loss = net_call_qty < 0

    max_risk_per_share = round(abs(min(0.0, min_pnl)), 2) if not unlimited_loss else None
    max_reward_per_share = round(max(0.0, max_pnl), 2) if not unlimited_profit else None
    rr = (
        round(max_reward_per_share / max_risk_per_share, 2)
        if (max_risk_per_share and max_risk_per_share > 0 and max_reward_per_share is not None)
        else None
    )

    # Net Portfolio Greeks & Carry (per 1 strategy unit = 100 shares)
    net_delta = 0.0
    net_gamma = 0.0
    net_theta_day = 0.0
    net_vega_1pct = 0.0
    net_extrinsic = 0.0
    for l in norm_legs:
        sgn = (1.0 if l["side"] == "BUY" else -1.0) * l["ratio"]
        net_delta += sgn * l["delta"] * 100.0
        net_gamma += sgn * l["gamma"] * 100.0
        net_theta_day += sgn * l["theta"] * 100.0
        net_vega_1pct += sgn * l["vega"] * 100.0
        intr = max(0.0, spot - l["strike"]) if l["right"] == "C" else max(0.0, l["strike"] - spot)
        net_extrinsic += sgn * max(0.0, l["mid"] - intr)

    effective_leverage = round(spot / net_debit, 2) if net_debit > 0.25 else None
    ann_carry_pct = None
    if len(norm_legs) == 1 and norm_legs[0]["side"] == "BUY":
        l0 = norm_legs[0]
        intr0 = max(0.0, spot - l0["strike"]) if l0["right"] == "C" else max(0.0, l0["strike"] - spot)
        ext0 = max(0.0, l0["mid"] - intr0)
        ann_carry_pct = round((ext0 / max(l0["strike"], 1.0)) / (max(l0["dte"], 1) / 365.0) * 100.0, 2)
    elif net_debit > 0 and front_dte:
        ann_carry_pct = round((net_extrinsic / spot) / (max(front_dte, 1) / 365.0) * 100.0, 2)

    risk_budget_usd = round(max(50.0, float(account_nav_usd) * (float(risk_pct) / 100.0)), 2)
    risk_per_ct = (max_risk_per_share * 100.0) if (max_risk_per_share and max_risk_per_share > 0) else (abs(net_debit) * 100.0)
    rec_contracts = max(1, int(risk_budget_usd // max(10.0, risk_per_ct))) if risk_per_ct > 0 else 1

    be_moves_pct = [round(((be / spot) - 1.0) * 100.0, 2) for be in breakevens]
    clean_legs = [{k: v for k, v in l.items() if k not in ("exp_date", "_iv_dec")} for l in norm_legs]

    return {
        "spot_px": round(spot, 2),
        "legs": clean_legs,
        "is_credit": net_debit < 0,
        "is_multi_expiry": is_multi_expiry,
        "eval_expiry": eval_exp_d.isoformat() if eval_exp_d else None,
        "front_dte": front_dte,
        "back_dte": back_dte,
        "net_debit_or_credit": round(net_debit, 2),
        "max_risk_per_share": max_risk_per_share,
        "max_reward_per_share": max_reward_per_share,
        "max_risk_per_contract_usd": round(risk_per_ct, 2),
        "max_reward_per_contract_usd": round(max_reward_per_share * 100.0, 2) if max_reward_per_share is not None else None,
        "unlimited_profit": unlimited_profit,
        "unlimited_loss": unlimited_loss,
        "target_rr": rr,
        "breakevens": breakevens,
        "breakeven_moves_pct": be_moves_pct,
        "recommended_contracts": rec_contracts,
        "total_max_risk_usd": round(rec_contracts * risk_per_ct, 2),
        "total_max_reward_usd": (
            round(rec_contracts * max_reward_per_share * 100.0, 2) if max_reward_per_share is not None else None
        ),
        "greeks": {
            "net_delta": round(net_delta, 1),
            "net_gamma": round(net_gamma, 2),
            "net_theta_usd_day": round(net_theta_day, 2),
            "net_vega_usd_1pct": round(net_vega_1pct, 2),
            "net_extrinsic_usd": round(net_extrinsic * 100.0, 0),
            "effective_leverage_x": effective_leverage,
            "annualized_carry_pct": ann_carry_pct,
        },
        "curve": curve,
    }


def fetch_trade_lab_chain(
    db: Database,
    ticker: str,
    *,
    user_handle: str = "bud",
    ensure_long_dated: bool = True,
) -> dict[str, Any] | None:
    """Loads full live options chains grouped by expiry (near-term + 90D–540D LEAPS) with Greeks & ATM implied move %."""
    sym = ticker.strip().upper()
    today_d = date.today()
    long_dated_refreshed = False

    with db.connection() as conn:
        comp = conn.execute(
            "SELECT id, ticker, name, sector, industry FROM companies WHERE ticker = %s",
            (sym,),
        ).fetchone()
        if not comp:
            return None
        cid = int(comp["id"])

        px_row = conn.execute(
            "SELECT close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
            (cid,),
        ).fetchone()
        spot = float(px_row["close"]) if px_row else None

        rf_row = conn.execute(
            "SELECT COALESCE(fed_funds, 4.5)::float8 AS rf FROM macro_regime_daily ORDER BY obs_date DESC LIMIT 1"
        ).fetchone()
        rf_rate = (float(rf_row["rf"]) / 100.0) if rf_row else 0.045

        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        con = None
        if u:
            crow = conn.execute(
                """
                SELECT consensus_score::float8 AS score, bullish_desks, bearish_desks, desks_reporting
                FROM v_user_consensus_signals
                WHERE user_id = %s AND company_id = %s
                """,
                (u["id"], cid),
            ).fetchone()
            con = dict(crow) if crow else None

        snap_meta = conn.execute(
            """
            SELECT MAX(ts) AS max_ts,
                   MAX(expiry_date - CURRENT_DATE) FILTER (WHERE ts >= now() - INTERVAL '48 hours') AS max_recent_dte
            FROM options_chain_snapshots
            WHERE company_id = %s
            """,
            (cid,),
        ).fetchone()
        max_ts = snap_meta["max_ts"] if snap_meta else None
        max_recent_dte = int(snap_meta["max_recent_dte"]) if (snap_meta and snap_meta["max_recent_dte"] is not None) else 0

    # On-demand live capture of longer-dated (90D / 180D / 365D+ LEAPS) expiries if missing in recent 48h cache
    if ensure_long_dated and str(comp.get("sector") or "") != "Crypto" and max_recent_dte < 85:
        now_mono = time.monotonic()
        last_try = _LONG_DATED_FETCH_COOLDOWN.get(sym, 0.0)
        if (now_mono - last_try) >= _LONG_DATED_COOLDOWN_SEC:
            _LONG_DATED_FETCH_COOLDOWN[sym] = now_mono
            try:
                from bfc.ingest.yahoo_free import YahooFreeIngestor

                ing = YahooFreeIngestor(db)
                min_dte_arg = 75 if max_recent_dte >= 14 else None
                res_ld = ing.snapshot_ticker_expiries(cid, sym, max_expiries=6 if min_dte_arg is None else 4, min_dte_only=min_dte_arg)
                if res_ld.get("contracts", 0) > 0:
                    long_dated_refreshed = True
            except Exception as exc:  # noqa: BLE001
                log.warning("On-demand long-dated chain skip %s: %s", sym, exc)

    with db.connection() as conn:
        if long_dated_refreshed or max_ts is None:
            m2 = conn.execute("SELECT MAX(ts) AS max_ts FROM options_chain_snapshots WHERE company_id = %s", (cid,)).fetchone()
            max_ts = m2["max_ts"] if m2 else max_ts

        chains_by_expiry: dict[str, dict[str, Any]] = {}
        if max_ts:
            rows = conn.execute(
                """
                SELECT DISTINCT ON (expiry_date, option_right, strike)
                       expiry_date, option_right, strike::float8 AS strike,
                       bid::float8 AS bid, ask::float8 AS ask,
                       CASE WHEN bid > 0 AND ask > 0 THEN ((bid + ask) / 2.0)::float8
                            ELSE COALESCE(NULLIF(ask, 0), NULLIF(bid, 0), NULLIF(last_price, 0), 0)::float8
                       END AS mid,
                       iv::float8 AS iv, open_interest AS oi, volume,
                       delta::float8 AS delta, gamma::float8 AS gamma,
                       theta::float8 AS theta, vega::float8 AS vega,
                       underlying_px::float8 AS underlying_px
                FROM options_chain_snapshots
                WHERE company_id = %s
                  AND ts >= %s - INTERVAL '48 hours'
                  AND expiry_date >= CURRENT_DATE
                ORDER BY expiry_date ASC, option_right ASC, strike ASC, ts DESC
                """,
                (cid, max_ts),
            ).fetchall()

            for r in rows:
                if spot is None and r["underlying_px"]:
                    spot = float(r["underlying_px"])
                exp_d = r["expiry_date"]
                dte = max(1, (exp_d - today_d).days)
                exp = str(exp_d)
                bucket = chains_by_expiry.setdefault(
                    exp,
                    {"expiry": exp, "dte": dte, "horizon": _horizon_tag(dte), "calls": [], "puts": []},
                )
                strike = float(r["strike"])
                # Wider moneyness window for longer-dated / LEAPS expiries so deep-ITM ~0.80Δ calls are included
                lo_m, hi_m = (0.45, 1.65) if dte >= 75 else (0.60, 1.40)
                if spot and (strike < spot * lo_m or strike > spot * hi_m):
                    continue
                mid_px = round(float(r["mid"] or 0.0), 2)
                if mid_px <= 0:
                    continue
                right_ch = "C" if str(r["option_right"]).upper().startswith("C") else "P"
                iv_raw = float(r["iv"]) if (r["iv"] and 0.02 < float(r["iv"]) < 4.5) else None
                bs_g = bs_greeks(spot, strike, dte / 365.0, rf_rate, iv_raw or 0.38, right_ch) if spot else None
                delta_v = float(r["delta"]) if r.get("delta") is not None else (bs_g["delta"] if bs_g else None)
                gamma_v = float(r["gamma"]) if r.get("gamma") is not None else (bs_g["gamma"] if bs_g else None)
                theta_v = float(r["theta"]) if r.get("theta") is not None else (bs_g["theta_per_day"] if bs_g else None)
                vega_v = float(r["vega"]) if r.get("vega") is not None else (bs_g["vega_per_1pct"] if bs_g else None)

                item: dict[str, Any] = {
                    "strike": strike,
                    "bid": round(float(r["bid"] or 0.0), 2),
                    "ask": round(float(r["ask"] or 0.0), 2),
                    "mid": mid_px,
                    "iv": round(iv_raw * 100.0, 1) if iv_raw else None,
                    "oi": int(r["oi"] or 0),
                    "vol": int(r["volume"] or 0),
                }
                if delta_v is not None:
                    item["delta"] = round(delta_v, 3)
                if gamma_v is not None:
                    item["gamma"] = round(gamma_v, 5)
                if theta_v is not None:
                    item["theta"] = round(theta_v, 4)
                if vega_v is not None:
                    item["vega"] = round(vega_v, 4)
                if right_ch == "C":
                    bucket["calls"].append(item)
                else:
                    bucket["puts"].append(item)

        # Select balanced expiries: 2 near-term (<20D), 3 swing (20-70D), and up to 5 longer-dated (>70D: Quarterly/6M/LEAPS)
        sorted_keys = sorted(chains_by_expiry.keys())
        near_short = [k for k in sorted_keys if 5 <= chains_by_expiry[k]["dte"] < 20] or [
            k for k in sorted_keys if chains_by_expiry[k]["dte"] < 20
        ]
        swing_keys = [k for k in sorted_keys if 20 <= chains_by_expiry[k]["dte"] <= 70]
        far_keys = [k for k in sorted_keys if chains_by_expiry[k]["dte"] > 70]
        picked_keys = near_short[:2] + swing_keys[:3] + far_keys[:5]
        if len(picked_keys) < 10:
            for k in sorted_keys:
                if k not in picked_keys:
                    picked_keys.append(k)
                if len(picked_keys) >= 10:
                    break
        picked_keys.sort()

        # Compute ATM straddle & implied move % for each selected expiry
        expiries_list: list[dict[str, Any]] = []
        for exp_k in picked_keys:
            b = chains_by_expiry[exp_k]
            b["calls"].sort(key=lambda x: x["strike"])
            b["puts"].sort(key=lambda x: x["strike"])
            imp_move_pct = None
            atm_straddle = None
            if spot and b["calls"] and b["puts"]:
                atm_c = min(b["calls"], key=lambda x: abs(x["strike"] - spot))
                atm_p = min(b["puts"], key=lambda x: abs(x["strike"] - spot))
                straddle_px = round(atm_c["mid"] + atm_p["mid"], 2)
                imp_move_pct = round(100.0 * straddle_px / spot, 1)
                atm_straddle = {
                    "call_strike": atm_c["strike"],
                    "put_strike": atm_p["strike"],
                    "call_mid": atm_c["mid"],
                    "put_mid": atm_p["mid"],
                    "straddle_usd": straddle_px,
                    "implied_move_pct": imp_move_pct,
                    "call_iv": atm_c["iv"],
                    "put_iv": atm_p["iv"],
                }
            expiries_list.append({**b, "implied_move_pct": imp_move_pct, "atm_straddle": atm_straddle})

    return {
        "ticker": sym,
        "name": comp["name"],
        "sector": comp["sector"],
        "spot_px": round(spot, 2) if spot else None,
        "as_of_ts": str(max_ts) if max_ts else None,
        "long_dated_refreshed": long_dated_refreshed,
        "has_long_dated": any(e.get("dte", 0) >= 85 for e in expiries_list),
        "consensus": con,
        "expiries": expiries_list,
    }


def execute_trade_lab_order(
    db: Database,
    settings: Settings,
    *,
    ticker: str,
    legs: Sequence[Mapping[str, Any]],
    qty: int,
    limit_price: float | None = None,
    slot_index: int = 1,
    actor: str = "bud",
) -> dict[str, Any]:
    """Routes a custom 1-leg, 2-leg, or 4-leg options order from Trade Lab to the user's Alpaca Paper slot."""
    router = AlpacaAccountRouter.for_user(settings, db, user_handle=actor)
    slots = router._slots
    idx = max(0, min(len(slots) - 1, int(slot_index) - 1))
    alp = slots[idx]
    if not alp.is_configured:
        raise ValueError(f"Your Alpaca Paper Account #{idx + 1} is not connected yet. Connect it in Paper Book → Broker Execution.")

    bcfg = get_broker_settings(db, settings)
    if bcfg["kill_switch"]:
        raise ValueError("Emergency Kill Switch is ACTIVE — disarm Kill Switch before submitting orders.")

    sym = ticker.strip().upper()
    order_ref = format_order_ref("manual", f"lab_{actor}")
    coid = f"{order_ref}_{sym}_{int(time.time())}"[:48]
    q = max(1, int(qty))

    if len(legs) == 1:
        l0 = legs[0]
        occ = format_occ_option_symbol(sym, str(l0["expiry"]), str(l0["right"]), float(l0["strike"]))
        side = str(l0.get("side") or "BUY").lower()
        body: dict[str, Any] = {
            "symbol": occ,
            "qty": str(q),
            "side": side,
            "type": "limit" if (limit_price and limit_price > 0) else "market",
            "time_in_force": "day",
            "client_order_id": coid,
        }
        if limit_price and limit_price > 0:
            body["limit_price"] = str(round(float(limit_price), 2))
        struct_kind = "long_call" if str(l0["right"]).upper().startswith("C") else "long_put"
    else:
        alp_legs = []
        for raw in legs:
            side = str(raw.get("side") or "BUY").lower()
            occ = format_occ_option_symbol(sym, str(raw["expiry"]), str(raw["right"]), float(raw["strike"]))
            alp_legs.append(
                {
                    "symbol": occ,
                    "ratio_qty": str(max(1, int(raw.get("ratio") or 1))),
                    "side": side,
                    "position_intent": "buy_to_open" if side == "buy" else "sell_to_open",
                }
            )
        body = {
            "order_class": "mleg",
            "qty": str(q),
            "type": "limit" if (limit_price is not None and abs(float(limit_price)) > 0) else "market",
            "time_in_force": "day",
            "legs": alp_legs,
            "client_order_id": coid,
        }
        if limit_price is not None and abs(float(limit_price)) > 0:
            body["limit_price"] = str(round(float(limit_price), 2))
        exps_set = {str(l.get("expiry") or "") for l in legs}
        rights_set = {str(l.get("right") or "").upper()[:1] for l in legs}
        if len(legs) == 4:
            struct_kind = "iron_condor"
        elif len(exps_set) > 1:
            strikes_set = {float(l.get("strike") or 0) for l in legs}
            struct_kind = "calendar_spread" if len(strikes_set) == 1 else "diagonal_spread"
        elif len(rights_set) > 1:
            sides_set = {str(l.get("side") or "").upper() for l in legs}
            struct_kind = "long_straddle" if sides_set == {"BUY"} else "collar"
        else:
            struct_kind = "call_spread" if str(legs[0]["right"]).upper().startswith("C") else "put_spread"

    with db.connection() as conn:
        crow = conn.execute("SELECT id FROM companies WHERE ticker = %s", (sym,)).fetchone()
        cid = int(crow["id"]) if crow else None

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(f"{alp._base}/v2/orders", headers=alp._headers(), json=body)
        if resp.status_code >= 400:
            err = resp.text[:350]
            alp._log_order(
                db,
                {
                    "account_id": alp.slot_label,
                    "order_ref": order_ref,
                    "source_type": "manual",
                    "company_id": cid,
                    "ticker": sym,
                    "structure_kind": struct_kind,
                    "side": "BUY",
                    "quantity": q,
                    "order_type": body["type"].upper(),
                    "limit_px": limit_price,
                    "legs_json": list(legs),
                    "status": "rejected",
                    "error_message": err,
                    "created_by": actor,
                },
            )
            return {"submitted": False, "status": "rejected", "error": err}
        order = resp.json()

    alp._log_order(
        db,
        {
            "account_id": alp.slot_label,
            "order_ref": order_ref,
            "source_type": "manual",
            "company_id": cid,
            "ticker": sym,
            "structure_kind": struct_kind,
            "side": "BUY",
            "quantity": q,
            "order_type": body["type"].upper(),
            "limit_px": limit_price,
            "legs_json": list(legs),
            "status": "filled" if order.get("status") == "filled" else "submitted",
            "error_message": f"TradeLab {alp.slot_label} #{str(order.get('id') or '')[:8]}",
            "created_by": actor,
        },
    )
    return {
        "submitted": True,
        "slot": alp.slot_label,
        "order_id": order.get("id"),
        "status": order.get("status"),
        "structure_kind": struct_kind,
        "qty": q,
    }
