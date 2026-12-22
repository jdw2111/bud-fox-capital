"""Tier-3 Deterministic Consensus Monitor & Trade Structurer.

Reads personalized per-user consensus from `v_user_consensus_signals`, selects
the optimal trade structure strictly honoring each user's allowed_instruments
(e.g., equity-only vs. vertical call spreads vs. collars) and live liquidity,
and enqueues a `trade_approvals` item for human Approve/Reject.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from bfc.db import Database
from bfc.models import TradeStructureProposal


@dataclass(frozen=True)
class MarketContext:
    ticker: str
    direction: str  # 'bullish' | 'bearish'
    consensus_score: float
    desks_aligned: str
    avg_iv: float | None
    option_oi: int
    option_spread_pct: float | None
    has_upcoming_binary: bool


def select_trade_structure(
    ctx: MarketContext,
    *,
    allowed_instruments: list[str],
    max_risk_pct: float = 1.5,
) -> TradeStructureProposal:
    """Deterministic play selector mapping consensus + vol + user rules -> trade expression."""
    allowed = {i.strip().lower() for i in allowed_instruments}
    is_bull = ctx.direction == "bullish"

    options_liquid = (
        ctx.option_oi >= 1000
        and ctx.option_spread_pct is not None
        and ctx.option_spread_pct <= 0.08
    )
    high_iv = ctx.avg_iv is not None and ctx.avg_iv >= 0.45

    # 1. Binary catalyst hedged collar if user allows collars (common for biotech specialists)
    if ctx.has_upcoming_binary and is_bull and "collar" in allowed and options_liquid:
        return TradeStructureProposal(
            ticker=ctx.ticker,
            direction="bullish",
            structure_kind="collar",
            rationale="Binary catalyst within window with liquid chain -> long equity + protective put / financed call.",
            max_risk_pct=max_risk_pct,
            target_rr=2.2,
            liquidity_checked=True,
            consensus_score=ctx.consensus_score,
            desks_aligned=ctx.desks_aligned,
        )

    # 2. Defined-risk vertical spread when IV is elevated or spread is preferred
    if is_bull and "call_spread" in allowed and options_liquid and (high_iv or ctx.has_upcoming_binary):
        return TradeStructureProposal(
            ticker=ctx.ticker,
            direction="bullish",
            structure_kind="call_spread",
            rationale="High consensus + elevated IV/catalyst + liquid chain -> 30-60D debit call spread to cap vega drag.",
            max_risk_pct=max_risk_pct,
            target_rr=2.5,
            liquidity_checked=True,
            consensus_score=ctx.consensus_score,
            desks_aligned=ctx.desks_aligned,
        )

    if (not is_bull) and "put_spread" in allowed and options_liquid:
        return TradeStructureProposal(
            ticker=ctx.ticker,
            direction="bearish",
            structure_kind="put_spread",
            rationale="Strong bearish alignment + liquid chain -> 30-60D debit put spread with defined max loss.",
            max_risk_pct=max_risk_pct,
            target_rr=2.5,
            liquidity_checked=True,
            consensus_score=ctx.consensus_score,
            desks_aligned=ctx.desks_aligned,
        )

    # 3. Equity expression when user excludes options OR options liquidity fails
    if is_bull and "equity" in allowed:
        note = (
            "User prefers equity or low-IV trend setup -> core equity long with hard stop."
            if options_liquid
            else "Options chain failed liquidity/spread gate -> downgraded cleanly to liquid equity long."
        )
        return TradeStructureProposal(
            ticker=ctx.ticker,
            direction="bullish",
            structure_kind="equity_long",
            rationale=note,
            max_risk_pct=max_risk_pct,
            target_rr=2.0,
            liquidity_checked=True,
            consensus_score=ctx.consensus_score,
            desks_aligned=ctx.desks_aligned,
        )

    if (not is_bull) and "equity_short" in allowed:
        return TradeStructureProposal(
            ticker=ctx.ticker,
            direction="bearish",
            structure_kind="equity_short",
            rationale="Bearish consensus with equity short permitted -> defined-stop short position.",
            max_risk_pct=max_risk_pct,
            target_rr=2.0,
            liquidity_checked=True,
            consensus_score=ctx.consensus_score,
            desks_aligned=ctx.desks_aligned,
        )

    return TradeStructureProposal(
        ticker=ctx.ticker,
        direction=ctx.direction,  # type: ignore[arg-type]
        structure_kind="no_trade",
        rationale="No permitted instrument passed liquidity & risk constraints -> downgraded to watchlist only.",
        max_risk_pct=0.0,
        target_rr=0.0,
        liquidity_checked=False,
        consensus_score=ctx.consensus_score,
        desks_aligned=ctx.desks_aligned,
    )


def fetch_latest_option_liquidity(conn, company_id: int) -> dict[str, float | int | None]:
    """Single shared latest-snapshot-only options liquidity evaluator (prevents multi-day OI double counting)."""
    opt = conn.execute(
        """
        WITH latest_ts AS (
            SELECT MAX(ts) AS max_ts
            FROM options_chain_snapshots
            WHERE company_id = %s AND ts >= now() - INTERVAL '7 days'
        )
        SELECT COALESCE(SUM(o.open_interest), 0) AS total_oi,
               AVG(o.iv) FILTER (
                   WHERE o.underlying_px > 0
                     AND o.strike BETWEEN o.underlying_px * 0.85 AND o.underlying_px * 1.15
               ) AS avg_iv,
               AVG(CASE WHEN o.ask > 0 AND o.bid > 0 AND o.ask >= o.bid THEN (o.ask - o.bid) / o.ask END) FILTER (
                   WHERE o.bid >= 0.20 AND o.ask >= o.bid AND o.open_interest >= 50
                     AND o.underlying_px > 0
                     AND o.strike BETWEEN o.underlying_px * 0.85 AND o.underlying_px * 1.15
               ) AS avg_spread
        FROM options_chain_snapshots o
        JOIN latest_ts lt ON o.ts = lt.max_ts
        WHERE o.company_id = %s
        """,
        (company_id, company_id),
    ).fetchone()
    return {
        "total_oi": int(opt["total_oi"] or 0) if opt else 0,
        "avg_iv": float(opt["avg_iv"]) if (opt and opt["avg_iv"] is not None) else None,
        "avg_spread": float(opt["avg_spread"]) if (opt and opt["avg_spread"] is not None) else None,
    }


def validate_vertical_spread_economics(
    long_leg: dict,
    short_leg: dict,
    structure_kind: str,
) -> dict[str, float] | None:
    """Validates conservative entry debit (long ask - short bid) and economic bounds (0 < debit < width)."""
    l_strike = float(long_leg.get("strike") or 0.0)
    s_strike = float(short_leg.get("strike") or 0.0)
    if structure_kind == "call_spread" and not (s_strike > l_strike):
        return None
    if structure_kind == "put_spread" and not (s_strike < l_strike):
        return None

    width = round(abs(l_strike - s_strike), 2)
    l_bid = float(long_leg.get("bid") or 0.0)
    l_ask = float(long_leg.get("ask") or 0.0)
    s_bid = float(short_leg.get("bid") or 0.0)
    s_ask = float(short_leg.get("ask") or 0.0)
    if l_bid <= 0 or l_ask < l_bid or s_bid <= 0 or s_ask < s_bid:
        return None

    # Conservative executable entry debit (buy long at ask, sell short at bid)
    exec_debit = round(l_ask - s_bid, 2)
    mid_debit = round(((l_bid + l_ask) / 2.0) - ((s_bid + s_ask) / 2.0), 2)
    if exec_debit <= 0.05 or exec_debit >= width or mid_debit <= 0.05 or mid_debit >= width:
        return None

    max_profit = round(width - exec_debit, 2)
    if max_profit <= 0.05:
        return None
    rr = round(max_profit / exec_debit, 2)
    be = round(l_strike + exec_debit, 2) if structure_kind == "call_spread" else round(l_strike - exec_debit, 2)
    return {
        "width": width,
        "net_debit": exec_debit,
        "mid_debit": mid_debit,
        "max_profit": max_profit,
        "target_rr": rr,
        "breakeven": be,
    }


class ConsensusEvaluator:
    """Scans `v_user_consensus_signals` and enqueues human-in-the-loop trade approvals."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _select_concrete_option_legs(conn, company_id: int, structure_kind: str) -> list[dict]:
        """Picks real, two-sided liquid strikes strictly from the latest options snapshot within 25-65 DTE."""
        if structure_kind not in ("call_spread", "put_spread", "collar"):
            return []

        contracts = conn.execute(
            """
            WITH latest_ts AS (
                SELECT MAX(ts) AS max_ts
                FROM options_chain_snapshots
                WHERE company_id = %s AND ts >= now() - INTERVAL '7 days'
            )
            SELECT o.expiry_date, o.option_right, o.strike::float8 AS strike,
                   o.bid::float8 AS bid, o.ask::float8 AS ask, o.last_price::float8 AS last_px,
                   o.open_interest, o.iv::float8 AS iv, o.underlying_px::float8 AS spot
            FROM options_chain_snapshots o
            JOIN latest_ts lt ON o.ts = lt.max_ts
            WHERE o.company_id = %s
              AND o.underlying_px IS NOT NULL AND o.underlying_px > 0
              AND o.bid IS NOT NULL AND o.bid > 0
              AND o.ask IS NOT NULL AND o.ask >= o.bid
            ORDER BY o.expiry_date ASC, o.open_interest DESC
            """,
            (company_id, company_id),
        ).fetchall()
        if not contracts:
            return []

        from datetime import date

        today = date.today()
        unique_exps = sorted({c["expiry_date"] for c in contracts})
        swing_exps = [e for e in unique_exps if 25 <= (e - today).days <= 65]
        if not swing_exps:
            return []
        target_exp = min(swing_exps, key=lambda e: abs((e - today).days - 42))
        by_exp = [c for c in contracts if c["expiry_date"] == target_exp]
        spot = float(by_exp[0]["spot"])

        def _closest(right: str, target_strike: float) -> dict | None:
            pool = [
                c for c in by_exp
                if c["option_right"] == right
                and float(c["bid"]) > 0
                and float(c["ask"]) >= float(c["bid"])
                and ((float(c["ask"]) - float(c["bid"])) / float(c["ask"])) <= 0.25
            ]
            if not pool:
                return None
            return min(pool, key=lambda c: abs(c["strike"] - target_strike))

        def _leg_dict(side: str, right_lbl: str, c: dict) -> dict:
            b = round(float(c["bid"]), 2)
            a = round(float(c["ask"]), 2)
            return {
                "side": side,
                "right": right_lbl,
                "expiry": str(target_exp),
                "strike": float(c["strike"]),
                "bid": b,
                "ask": a,
                "mid": round((b + a) / 2.0, 2),
                "oi": int(c["open_interest"] or 0),
            }

        legs: list[dict] = []
        if structure_kind == "call_spread":
            long_leg = _closest("C", spot)
            short_leg = _closest("C", spot * 1.07)
            if long_leg and short_leg and short_leg["strike"] > long_leg["strike"]:
                l_d = _leg_dict("BUY", "CALL", long_leg)
                s_d = _leg_dict("SELL", "CALL", short_leg)
                if validate_vertical_spread_economics(l_d, s_d, "call_spread") is not None:
                    legs = [l_d, s_d]
        elif structure_kind == "put_spread":
            long_leg = _closest("P", spot)
            short_leg = _closest("P", spot * 0.93)
            if long_leg and short_leg and short_leg["strike"] < long_leg["strike"]:
                l_d = _leg_dict("BUY", "PUT", long_leg)
                s_d = _leg_dict("SELL", "PUT", short_leg)
                if validate_vertical_spread_economics(l_d, s_d, "put_spread") is not None:
                    legs = [l_d, s_d]
        elif structure_kind == "collar":
            put_leg = _closest("P", spot * 0.94)
            call_leg = _closest("C", spot * 1.08)
            if put_leg and call_leg:
                legs = [
                    {"side": "BUY", "right": "EQUITY", "expiry": "SPOT", "strike": round(spot, 2), "bid": round(spot, 2), "ask": round(spot, 2), "mid": round(spot, 2), "oi": 0},
                    _leg_dict("BUY", "PUT", put_leg),
                    _leg_dict("SELL", "CALL", call_leg),
                ]
        return legs

    def evaluate_and_enqueue_approvals(self) -> list[int]:
        approval_ids: list[int] = []
        with self._db.connection() as conn:
            signals = conn.execute(
                """
                SELECT s.*, up.allowed_instruments, up.max_risk_per_trade_pct
                FROM v_user_consensus_signals s
                JOIN user_profiles up ON up.user_id = s.user_id
                WHERE s.qualifies_for_structuring = true
                ORDER BY ABS(s.consensus_score) DESC
                """
            ).fetchall()

            for sig in signals:
                # Skip if user already has a pending/approved trade approval for this ticker in last 24h
                dup = conn.execute(
                    """
                    SELECT 1 FROM trade_approvals
                    WHERE user_id = %s AND company_id = %s
                      AND decision IN ('pending','approved')
                      AND created_at >= now() - INTERVAL '24 hours'
                    LIMIT 1
                    """,
                    (sig["user_id"], sig["company_id"]),
                ).fetchone()
                if dup:
                    continue

                # Fetch latest single-snapshot options liquidity (no multi-day OI double counting)
                opt = fetch_latest_option_liquidity(conn, sig["company_id"])
                has_bin = bool(
                    conn.execute(
                        """
                        SELECT 1 FROM corporate_events
                        WHERE company_id = %s AND is_binary
                          AND event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + INTERVAL '30 days')
                        LIMIT 1
                        """,
                        (sig["company_id"],),
                    ).fetchone()
                )

                direction = "bullish" if float(sig["consensus_score"]) >= 0 else "bearish"
                aligned = (
                    f"{sig['bullish_desks']}/{sig['desks_reporting']} bullish"
                    if direction == "bullish"
                    else f"{sig['bearish_desks']}/{sig['desks_reporting']} bearish"
                )
                allowed_list = list(sig["allowed_instruments"])
                proposal = select_trade_structure(
                    MarketContext(
                        ticker=sig["ticker"],
                        direction=direction,
                        consensus_score=float(sig["consensus_score"]),
                        desks_aligned=aligned,
                        avg_iv=opt["avg_iv"],
                        option_oi=int(opt["total_oi"] or 0),
                        option_spread_pct=opt["avg_spread"],
                        has_upcoming_binary=has_bin,
                    ),
                    allowed_instruments=allowed_list,
                    max_risk_pct=float(sig["max_risk_per_trade_pct"]),
                )
                if proposal.structure_kind == "no_trade":
                    continue

                if proposal.structure_kind in ("call_spread", "put_spread", "collar"):
                    concrete_legs = self._select_concrete_option_legs(conn, sig["company_id"], proposal.structure_kind)
                    if not concrete_legs:
                        # Never enqueue an options proposal without valid two-sided executable legs
                        allowed_set = {a.strip().lower() for a in allowed_list}
                        if direction == "bullish" and "equity" in allowed_set:
                            proposal = proposal.model_copy(
                                update={
                                    "structure_kind": "equity_long",
                                    "rationale": "No valid 25-65D two-sided option spread legs -> downgraded cleanly to liquid equity long.",
                                    "target_rr": 2.0,
                                }
                            )
                        elif direction == "bearish" and "equity_short" in allowed_set:
                            proposal = proposal.model_copy(
                                update={
                                    "structure_kind": "equity_short",
                                    "rationale": "No valid 25-65D two-sided option spread legs -> downgraded cleanly to defined-stop equity short.",
                                    "target_rr": 2.0,
                                }
                            )
                        else:
                            continue
                    else:
                        updates: dict = {"legs": concrete_legs}
                        if len(concrete_legs) == 2 and proposal.structure_kind in ("call_spread", "put_spread"):
                            econ = validate_vertical_spread_economics(concrete_legs[0], concrete_legs[1], proposal.structure_kind)
                            if econ is None:
                                continue
                            updates["target_rr"] = econ["target_rr"]
                            updates["rationale"] = (
                                f"{proposal.rationale} Exec debit ${econ['net_debit']:.2f} (mid ${econ['mid_debit']:.2f}) / "
                                f"max profit ${econ['max_profit']:.2f} (BE ${econ['breakeven']:.2f}, {econ['target_rr']:.2f}x R:R)."
                            )
                        proposal = proposal.model_copy(update=updates)

                # Attach trade_idea node to latest exploration for this company
                exp = conn.execute(
                    "SELECT id FROM explorations WHERE company_id = %s ORDER BY created_at DESC LIMIT 1",
                    (sig["company_id"],),
                ).fetchone()
                if not exp:
                    continue

                idea = conn.execute(
                    """
                    INSERT INTO exploration_nodes (exploration_id, kind, desk_code, state, origin, payload)
                    VALUES (%s, 'trade_idea', 'trade_structurer', 'proposed', 'consensus_engine', %s::jsonb)
                    RETURNING id
                    """,
                    (exp["id"], proposal.model_dump_json()),
                ).fetchone()
                assert idea is not None
                conn.execute(
                    "INSERT INTO exploration_anchors (node_id, company_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (idea["id"], sig["company_id"]),
                )

                app = conn.execute(
                    """
                    INSERT INTO trade_approvals (user_id, company_id, trade_idea_node_id, proposed_structure)
                    VALUES (%s, %s, %s, %s::jsonb)
                    RETURNING id
                    """,
                    (sig["user_id"], sig["company_id"], idea["id"], json.dumps(proposal.model_dump(mode="json"))),
                ).fetchone()
                assert app is not None
                approval_ids.append(app["id"])

            conn.commit()
        return approval_ids
