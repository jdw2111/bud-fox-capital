"""Baseline Momentum Proxy Sandbox ($0 LLM Null Hypothesis).

Simulates a simple multi-horizon momentum proxy (20D/60D return + 50D trend) across
the current active universe to serve as a $0 baseline null hypothesis that live
14-desk LLM consensus must beat out-of-sample.
NOTE: Current-universe simulation (subject to survivorship/current-liquidity bias).
Never optimize live consensus thresholds against this momentum proxy.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from bfc.db import Database


def compute_backtest_stats(
    equity_curve: Sequence[Mapping[str, Any]],
    closed_trades: Sequence[Mapping[str, Any]],
    *,
    starting_capital: float = 100000.0,
) -> dict[str, Any]:
    """Computes Total Return, Alpha vs SPY, Sharpe, Max Drawdown, Win Rate & Profit Factor."""
    if not equity_curve:
        return {
            "total_return_pct": 0.0,
            "spy_return_pct": 0.0,
            "alpha_vs_spy_pct": 0.0,
            "sharpe_ratio": None,
            "max_drawdown_pct": 0.0,
            "win_rate_pct": None,
            "profit_factor": None,
            "total_trades": len(closed_trades),
            "avg_trade_ret_pct": None,
        }

    navs = [float(p["nav"]) for p in equity_curve]
    end_nav = navs[-1]
    tot_ret = round(((end_nav / starting_capital) - 1.0) * 100.0, 2)
    spy_ret = round(float(equity_curve[-1].get("spy_ret_pct") or 0.0), 2)

    # Max drawdown
    peak = navs[0]
    max_dd = 0.0
    daily_rets: list[float] = []
    for i, n in enumerate(navs):
        if n > peak:
            peak = n
        if peak > 0:
            dd = ((n / peak) - 1.0) * 100.0
            if dd < max_dd:
                max_dd = dd
        if i > 0 and navs[i - 1] > 0:
            daily_rets.append((n / navs[i - 1]) - 1.0)

    # Annualized Sharpe (rf=0 for simplicity)
    sharpe: float | None = None
    if len(daily_rets) >= 10:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / max(1, len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        if std_r > 1e-9:
            sharpe = round((mean_r / std_r) * math.sqrt(252.0), 2)

    wins = [t for t in closed_trades if float(t["pnl_usd"]) > 0]
    losses = [t for t in closed_trades if float(t["pnl_usd"]) < 0]
    gross_win = sum(float(t["pnl_usd"]) for t in wins)
    gross_loss = abs(sum(float(t["pnl_usd"]) for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (9.99 if gross_win > 0 else None)
    wr = round(100.0 * len(wins) / len(closed_trades), 1) if closed_trades else None
    avg_ret = (
        round(sum(float(t["ret_pct"]) for t in closed_trades) / len(closed_trades), 2)
        if closed_trades
        else None
    )

    return {
        "final_nav_usd": round(end_nav, 2),
        "total_return_pct": tot_ret,
        "spy_return_pct": spy_ret,
        "alpha_vs_spy_pct": round(tot_ret - spy_ret, 2),
        "sharpe_ratio": sharpe,
        "max_drawdown_pct": round(max_dd, 2),
        "win_rate_pct": wr,
        "profit_factor": pf,
        "total_trades": len(closed_trades),
        "avg_trade_ret_pct": avg_ret,
    }


def simulate_signal_replay(
    *,
    dates: Sequence[str],
    closes_by_date: Mapping[str, Mapping[int, float]],
    signals_by_date: Mapping[str, Sequence[Mapping[str, Any]]],
    spy_by_date: Mapping[str, float],
    ticker_by_cid: Mapping[int, str],
    starting_capital: float = 100000.0,
    min_abs_score: float = 0.50,
    direction_mode: str = "long_short",
    stop_loss_pct: float = 8.0,
    take_profit_pct: float = 20.0,
    max_hold_days: int = 35,
    max_positions: int = 12,
    position_size_pct: float = 8.0,
) -> dict[str, Any]:
    """Pure deterministic daily-bar strategy simulator with stops, targets, time stops & SPY benchmark."""
    cash = float(starting_capital)
    open_pos: dict[int, dict[str, Any]] = {}
    closed_trades: list[dict[str, Any]] = []
    curve: list[dict[str, Any]] = []
    base_spy = None

    for day_idx, d in enumerate(dates):
        day_px = closes_by_date.get(d) or {}
        spy_px = spy_by_date.get(d)
        if base_spy is None and spy_px and spy_px > 0:
            base_spy = spy_px

        # 1. Mark & process exits on open positions
        to_close: list[tuple[int, float, str]] = []
        for cid, pos in open_pos.items():
            px = day_px.get(cid)
            if not px or px <= 0:
                continue
            pos["last_px"] = px
            is_long = pos["direction"] == "bullish"
            raw_ret = ((px / pos["entry_px"]) - 1.0) * 100.0
            dir_ret = raw_ret if is_long else -raw_ret
            held_days = day_idx - pos["entry_idx"]
            if dir_ret <= -stop_loss_pct:
                to_close.append((cid, px, "stop_loss"))
            elif dir_ret >= take_profit_pct:
                to_close.append((cid, px, "take_profit"))
            elif held_days >= max_hold_days:
                to_close.append((cid, px, "max_hold"))

        for cid, exit_px, reason in to_close:
            pos = open_pos.pop(cid)
            is_long = pos["direction"] == "bullish"
            raw_ret = (exit_px / pos["entry_px"]) - 1.0
            dir_ret = raw_ret if is_long else -raw_ret
            pnl_usd = pos["allocated_usd"] * dir_ret
            cash += pos["allocated_usd"] + pnl_usd
            closed_trades.append(
                {
                    "ticker": ticker_by_cid.get(cid, str(cid)),
                    "direction": pos["direction"],
                    "entry_date": pos["entry_date"],
                    "exit_date": d,
                    "entry_px": round(pos["entry_px"], 2),
                    "exit_px": round(exit_px, 2),
                    "ret_pct": round(dir_ret * 100.0, 2),
                    "pnl_usd": round(pnl_usd, 2),
                    "exit_reason": reason,
                }
            )

        # 2. Compute current NAV
        deployed_val = 0.0
        for pos in open_pos.values():
            px = pos["last_px"]
            is_long = pos["direction"] == "bullish"
            raw_ret = (px / pos["entry_px"]) - 1.0
            dir_ret = raw_ret if is_long else -raw_ret
            deployed_val += pos["allocated_usd"] * (1.0 + dir_ret)
        nav = cash + deployed_val

        # 3. Enter top qualifying signals up to max_positions
        day_sigs = signals_by_date.get(d) or []
        slots = max_positions - len(open_pos)
        if slots > 0 and cash >= 500.0 and day_sigs:
            for sig in day_sigs:
                if slots <= 0 or cash < 500.0:
                    break
                cid = int(sig["company_id"])
                if cid in open_pos:
                    continue
                score = float(sig["score"])
                if abs(score) < min_abs_score:
                    continue
                direction = "bullish" if score > 0 else "bearish"
                if direction_mode == "long_only" and direction != "bullish":
                    continue
                if direction_mode == "short_only" and direction != "bearish":
                    continue
                px = day_px.get(cid)
                if not px or px <= 0:
                    continue
                alloc = round(min(cash, nav * (position_size_pct / 100.0)), 2)
                if alloc < 500.0:
                    continue
                open_pos[cid] = {
                    "direction": direction,
                    "entry_px": px,
                    "last_px": px,
                    "allocated_usd": alloc,
                    "entry_idx": day_idx,
                    "entry_date": d,
                }
                cash -= alloc
                slots -= 1

        spy_ret = round(((spy_px / base_spy) - 1.0) * 100.0, 2) if (spy_px and base_spy and base_spy > 0) else 0.0
        curve.append(
            {
                "d": d,
                "nav": round(nav, 2),
                "ret_pct": round(((nav / starting_capital) - 1.0) * 100.0, 2),
                "spy_ret_pct": spy_ret,
                "open_pos": len(open_pos),
            }
        )

    # Mark any still-open positions as MTM trades for summary completeness
    for cid, pos in open_pos.items():
        is_long = pos["direction"] == "bullish"
        raw_ret = (pos["last_px"] / pos["entry_px"]) - 1.0
        dir_ret = raw_ret if is_long else -raw_ret
        closed_trades.append(
            {
                "ticker": ticker_by_cid.get(cid, str(cid)),
                "direction": pos["direction"],
                "entry_date": pos["entry_date"],
                "exit_date": dates[-1] if dates else "",
                "entry_px": round(pos["entry_px"], 2),
                "exit_px": round(pos["last_px"], 2),
                "ret_pct": round(dir_ret * 100.0, 2),
                "pnl_usd": round(pos["allocated_usd"] * dir_ret, 2),
                "exit_reason": "open_mtm",
            }
        )

    stats = compute_backtest_stats(curve, closed_trades, starting_capital=starting_capital)
    # Downsample curve cleanly for UI rendering (<= 90 points)
    step = max(1, len(curve) // 90)
    sampled = curve[::step]
    if curve and sampled[-1]["d"] != curve[-1]["d"]:
        sampled.append(curve[-1])

    return {
        "stats": stats,
        "curve": sampled,
        "sample_trades": sorted(closed_trades, key=lambda x: abs(x["pnl_usd"]), reverse=True)[:20],
    }


def run_strategy_backtest(
    db: Database,
    *,
    days: int = 252,
    universe_pack: str = "sp500",
    min_abs_score: float = 0.50,
    direction_mode: str = "long_short",
    stop_loss_pct: float = 8.0,
    take_profit_pct: float = 20.0,
    max_hold_days: int = 35,
    max_positions: int = 12,
    position_size_pct: float = 8.0,
    run_grid: bool = True,
) -> dict[str, Any]:
    """Loads real TimescaleDB prices for top liquid names in `universe_pack` and runs full replay + preset grid."""
    lookback = max(90, min(730, int(days)))
    with db.connection() as conn:
        spy_row = conn.execute("SELECT id FROM companies WHERE ticker = 'SPY' LIMIT 1").fetchone()
        spy_cid = int(spy_row["id"]) if spy_row else None

        if universe_pack and universe_pack != "all":
            comps = conn.execute(
                """
                SELECT c.id, c.ticker
                FROM companies c
                JOIN universe_pack_members pm ON pm.company_id = c.id
                WHERE c.is_active AND NOT c.is_etf AND pm.pack_code = %s
                ORDER BY COALESCE(c.adv_usd_20d, 0) DESC
                LIMIT 120
                """,
                (universe_pack,),
            ).fetchall()
        else:
            comps = conn.execute(
                """
                SELECT id, ticker FROM companies
                WHERE is_active AND NOT is_etf
                ORDER BY COALESCE(adv_usd_20d, 0) DESC
                LIMIT 120
                """
            ).fetchall()

        cids = [int(c["id"]) for c in comps]
        ticker_by_cid = {int(c["id"]): str(c["ticker"]) for c in comps}
        fetch_cids = [*cids, spy_cid] if spy_cid else cids

        bars = conn.execute(
            """
            SELECT company_id, ts::date AS d, close::float8 AS close
            FROM market_bars_1m
            WHERE company_id = ANY(%s)
              AND ts >= now() - make_interval(days => %s)
              AND close > 0
            ORDER BY ts ASC
            """,
            (fetch_cids, lookback + 90),
        ).fetchall()

    # Build date-indexed close matrices & multi-factor signal proxy (20D/60D momentum + SMA50 trend)
    series_by_cid: dict[int, list[tuple[str, float]]] = {}
    closes_by_date: dict[str, dict[int, float]] = {}
    spy_by_date: dict[str, float] = {}

    for b in bars:
        cid = int(b["company_id"])
        d = str(b["d"])
        c = float(b["close"])
        if spy_cid and cid == spy_cid:
            spy_by_date[d] = c
            continue
        series_by_cid.setdefault(cid, []).append((d, c))
        closes_by_date.setdefault(d, {})[cid] = c

    all_dates = sorted(closes_by_date.keys())
    if len(all_dates) > lookback:
        sim_dates = all_dates[-lookback:]
    else:
        sim_dates = all_dates
    sim_date_set = set(sim_dates)

    # Weekly rebalance signal generation using 20D/60D momentum + 50D SMA trend proxy mapped to [-1, +1]
    signals_by_date: dict[str, list[dict[str, Any]]] = {}
    for cid, pts in series_by_cid.items():
        if len(pts) < 62:
            continue
        for i in range(60, len(pts), 5):  # evaluate every 5 trading days
            d, cur = pts[i]
            if d not in sim_date_set:
                continue
            r20 = (cur / pts[i - 20][1]) - 1.0
            r60 = (cur / pts[i - 60][1]) - 1.0
            sma50 = sum(p[1] for p in pts[i - 50 : i]) / 50.0
            trend = (cur / sma50) - 1.0
            # Composite score scaled cleanly into [-1, +1]
            raw_sig = (r20 * 2.5) + (r60 * 1.5) + (trend * 3.0)
            score = round(math.tanh(raw_sig), 3)
            if abs(score) >= 0.35:
                signals_by_date.setdefault(d, []).append({"company_id": cid, "score": score})

    for d in signals_by_date:
        signals_by_date[d].sort(key=lambda x: abs(x["score"]), reverse=True)

    primary = simulate_signal_replay(
        dates=sim_dates,
        closes_by_date=closes_by_date,
        signals_by_date=signals_by_date,
        spy_by_date=spy_by_date,
        ticker_by_cid=ticker_by_cid,
        min_abs_score=min_abs_score,
        direction_mode=direction_mode,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
        max_hold_days=max_hold_days,
        max_positions=max_positions,
        position_size_pct=position_size_pct,
    )

    grid_results: list[dict[str, Any]] = []
    if run_grid:
        presets = [
            ("Sniper Tight (0.65+ · 6% SL)", {"min_abs_score": 0.65, "stop_loss_pct": 6.0, "take_profit_pct": 18.0, "direction_mode": direction_mode}),
            ("Balanced (0.50+ · 8% SL)", {"min_abs_score": 0.50, "stop_loss_pct": 8.0, "take_profit_pct": 20.0, "direction_mode": direction_mode}),
            ("Wide Trend (0.45+ · 12% SL)", {"min_abs_score": 0.45, "stop_loss_pct": 12.0, "take_profit_pct": 30.0, "direction_mode": direction_mode}),
            ("Long-Only Tilt (0.50+)", {"min_abs_score": 0.50, "stop_loss_pct": 8.0, "take_profit_pct": 22.0, "direction_mode": "long_only"}),
            ("Short-Only Hedge (0.55+)", {"min_abs_score": 0.55, "stop_loss_pct": 8.0, "take_profit_pct": 20.0, "direction_mode": "short_only"}),
        ]
        for label, ov in presets:
            r = simulate_signal_replay(
                dates=sim_dates,
                closes_by_date=closes_by_date,
                signals_by_date=signals_by_date,
                spy_by_date=spy_by_date,
                ticker_by_cid=ticker_by_cid,
                max_hold_days=max_hold_days,
                max_positions=max_positions,
                position_size_pct=position_size_pct,
                **ov,
            )
            grid_results.append({"preset": label, **ov, **r["stats"]})

    return {
        "params": {
            "days": lookback,
            "universe_pack": universe_pack,
            "symbols_tested": len(cids),
            "min_abs_score": min_abs_score,
            "direction_mode": direction_mode,
            "stop_loss_pct": stop_loss_pct,
            "take_profit_pct": take_profit_pct,
            "max_hold_days": max_hold_days,
            "max_positions": max_positions,
            "position_size_pct": position_size_pct,
        },
        **primary,
        "preset_grid": grid_results,
    }
