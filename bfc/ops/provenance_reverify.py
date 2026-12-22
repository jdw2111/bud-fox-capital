"""Point-in-time provenance re-verification for recently scored desk verdicts.

Re-runs the strict zero-hallucination `verify_fact_provenance` check against the
verdict's reconstructed evidence packet + immutable historical `evidence_snapshots`,
`options_surface_daily`, and `market_bars_1m` point-in-time price stats (zero LLM calls).
Only upgrades `verified_provenance` from FALSE -> TRUE when 100% of `evidence_quotes`
match verbatim under the upgraded normalizer.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from typing import Any

from bfc.agents.tools import build_desk_evidence_packet
from bfc.db import Database
from bfc.ops.credit_context import evaluate_anti_capitulation_guardrail
from bfc.provenance import verify_fact_provenance


def _compute_stats_from_bars(hist_closes: list[dict[str, Any]]) -> dict[str, Any] | None:
    closes = [r["close"] for r in hist_closes if r["close"] and r["close"] > 0]
    if not closes:
        return None
    latest_c = closes[-1]
    sma50 = round(sum(closes[-50:]) / len(closes[-50:]), 2) if len(closes) >= 20 else None
    sma200 = round(sum(closes[-200:]) / len(closes[-200:]), 2) if len(closes) >= 100 else None
    last_252 = hist_closes[-252:]
    high_52w = round(max(r["high"] for r in last_252), 2)
    low_52w = round(min(r["low"] for r in last_252), 2)

    def _ret(n: int) -> float | None:
        if len(closes) <= n:
            return None
        return round((latest_c / closes[-1 - n] - 1.0) * 100.0, 2)

    def _ann_vol(n: int) -> float | None:
        sub = closes[-(n + 1) :]
        if len(sub) < 10:
            return None
        rs = [(sub[i] / sub[i - 1]) - 1.0 for i in range(1, len(sub))]
        mean = sum(rs) / len(rs)
        var = sum((x - mean) ** 2 for x in rs) / max(1, len(rs) - 1)
        return round((var ** 0.5) * (252 ** 0.5) * 100.0, 1)

    adv_20d = None
    last_20 = [r for r in hist_closes[-20:] if r.get("close") and r.get("volume")]
    if last_20:
        adv_20d = int(round(sum(float(r["close"]) * float(r["volume"]) for r in last_20) / len(last_20)))

    return {
        "bars_5y_count": len(closes),
        "history_start": str(hist_closes[0]["d"]),
        "latest_close": round(latest_c, 2),
        "sma_50": sma50,
        "pct_vs_sma50": round((latest_c / sma50 - 1.0) * 100.0, 2) if sma50 else None,
        "sma_200": sma200,
        "pct_vs_sma200": round((latest_c / sma200 - 1.0) * 100.0, 2) if sma200 else None,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "pct_from_52w_high": round((latest_c / high_52w - 1.0) * 100.0, 2) if high_52w else None,
        "ret_1m_pct": _ret(21),
        "ret_3m_pct": _ret(63),
        "ret_1y_pct": _ret(252),
        "ret_3y_pct": _ret(756),
        "ret_5y_pct": _ret(len(closes) - 1) if len(closes) >= 252 else None,
        "realized_vol_20d_ann_pct": _ann_vol(20),
        "realized_vol_252d_ann_pct": _ann_vol(252),
        "adv_usd_20d": adv_20d,
    }


def _build_historical_extras(
    conn,
    *,
    company_id: int,
    as_of_ts: datetime,
    macro_snaps_cache: list[str],
    macro_cap_idx: float | None,
    macro_spread_phase: str | None,
) -> list[str]:
    extras: list[str] = list(macro_snaps_cache)

    # Immutable point-in-time company evidence snapshots within +/- window of verdict
    snaps = conn.execute(
        """
        SELECT source_vendor, snapshot_kind, payload
        FROM evidence_snapshots
        WHERE company_id = %s
          AND created_at <= %s + INTERVAL '10 minutes'
          AND created_at >= %s - INTERVAL '14 days'
        ORDER BY created_at DESC
        LIMIT 16
        """,
        (company_id, as_of_ts, as_of_ts),
    ).fetchall()
    for s in snaps:
        extras.append(
            f"HIST_SNAPSHOT[{s['source_vendor']}:{s['snapshot_kind']}]: "
            + json.dumps(s["payload"], default=str, sort_keys=True)
        )

    # Recent options_surface_daily rows up to verdict date (so prior-day UOA contracts verify)
    surfs = conn.execute(
        """
        SELECT trade_date, iv30::float8 AS iv30, iv60::float8 AS iv60,
               term_slope::float8 AS term_slope, skew_25d::float8 AS skew_25d,
               iv_rank_252d::float8 AS iv_rank_252d,
               put_call_vol_ratio::float8 AS put_call_vol_ratio,
               uoa_score::float8 AS uoa_score, unusual_contracts_json
        FROM options_surface_daily
        WHERE company_id = %s AND trade_date <= (%s::date + 1)
        ORDER BY trade_date DESC
        LIMIT 3
        """,
        (company_id, as_of_ts),
    ).fetchall()
    for sf in surfs:
        extras.append("HIST_OPTIONS_SURFACE: " + json.dumps(dict(sf), default=str, sort_keys=True))

    # Point-in-time MULTI_YEAR_PRICE_STATS for the verdict's date and up to 2 prior trading bars
    bars = conn.execute(
        """
        SELECT ts::date AS d, close::float8 AS close, high::float8 AS high,
               low::float8 AS low, volume::float8 AS volume
        FROM market_bars_1m
        WHERE company_id = %s
          AND ts >= %s - INTERVAL '5 years'
          AND ts::date <= %s::date
        ORDER BY ts ASC
        """,
        (company_id, as_of_ts, as_of_ts),
    ).fetchall()
    if bars:
        for drop in (0, 1, 2):
            sub = bars[:-drop] if drop > 0 else bars
            if not sub:
                continue
            st = _compute_stats_from_bars(sub)
            if not st:
                continue
            extras.append("HIST_PRICE_STATS: " + json.dumps(st, sort_keys=True))
            guard = evaluate_anti_capitulation_guardrail(
                capitulation_index=macro_cap_idx,
                spread_phase=macro_spread_phase,
                stock_pct_vs_sma200=st.get("pct_vs_sma200"),
                stock_ret_1m_pct=st.get("ret_1m_pct"),
            )
            if guard["triggered"]:
                extras.append("\n".join(f"- {r}" for r in guard["reasons"]))

    return extras


def reverify_recent_provenance(
    db: Database,
    *,
    hours: int = 48,
    apply: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """Re-verifies failed `desk_verdicts` from the last `hours` hours against point-in-time evidence."""
    with db.connection() as conn:
        lim_sql = f"LIMIT {int(limit)}" if limit else ""
        rows = conn.execute(
            f"""
            SELECT dv.id AS verdict_id, dv.node_id, dv.company_id, dv.desk_code,
                   dv.exploration_id, dv.as_of_ts,
                   COALESCE(n.payload -> 'evidence_quotes', '[]'::jsonb) AS quotes,
                   n.payload ->> 'provenance_reason' AS orig_reason
            FROM desk_verdicts dv
            JOIN exploration_nodes n ON n.id = dv.node_id
            WHERE dv.created_at > now() - (%s || ' hours')::interval
              AND NOT dv.verified_provenance
            ORDER BY dv.company_id, dv.desk_code, dv.id DESC
            {lim_sql}
            """,
            (int(hours),),
        ).fetchall()

        # Preload macro/crypto-macro snapshots once (company_id IS NULL)
        macro_rows = conn.execute(
            """
            SELECT source_vendor, snapshot_kind, payload
            FROM evidence_snapshots
            WHERE company_id IS NULL
              AND created_at > now() - INTERVAL '14 days'
            ORDER BY created_at DESC
            LIMIT 24
            """
        ).fetchall()
        macro_snaps_cache = [
            f"HIST_MACRO[{m['source_vendor']}:{m['snapshot_kind']}]: "
            + json.dumps(m["payload"], default=str, sort_keys=True)
            for m in macro_rows
        ]
        mr = conn.execute(
            "SELECT capitulation_index::float8 AS cap, spread_phase FROM macro_regime_daily ORDER BY obs_date DESC LIMIT 1"
        ).fetchone()
        macro_cap_idx = float(mr["cap"]) if (mr and mr["cap"] is not None) else None
        macro_spread_phase = str(mr["spread_phase"]) if (mr and mr["spread_phase"]) else None

    checked = 0
    recovered = 0
    recovered_by_desk: dict[str, int] = defaultdict(int)
    checked_by_desk: dict[str, int] = defaultdict(int)
    to_update: list[tuple[int, int]] = []

    base_pkt_cache: dict[tuple[int, str], list[str]] = {}
    hist_cache: dict[tuple[int, str], list[str]] = {}

    with db.connection() as conn:
        for r in rows:
            checked += 1
            desk = str(r["desk_code"])
            checked_by_desk[desk] += 1
            quotes = r["quotes"] or []
            if not quotes:
                continue

            cid = int(r["company_id"])
            pkey = (cid, desk)
            if pkey not in base_pkt_cache:
                pkt = build_desk_evidence_packet(
                    db, company_id=cid, desk_code=desk, exploration_id=int(r["exploration_id"])
                )
                base_pkt_cache[pkey] = pkt.raw_tool_outputs

            # Fast path: check against current packet first
            res = verify_fact_provenance(quotes, base_pkt_cache[pkey])
            if not res.verified:
                hkey = (cid, str(r["as_of_ts"].date()))
                if hkey not in hist_cache:
                    hist_cache[hkey] = _build_historical_extras(
                        conn,
                        company_id=cid,
                        as_of_ts=r["as_of_ts"],
                        macro_snaps_cache=macro_snaps_cache,
                        macro_cap_idx=macro_cap_idx,
                        macro_spread_phase=macro_spread_phase,
                    )
                res = verify_fact_provenance(quotes, base_pkt_cache[pkey] + hist_cache[hkey])

            if res.verified:
                recovered += 1
                recovered_by_desk[desk] += 1
                to_update.append((int(r["verdict_id"]), int(r["node_id"])))

        if apply and to_update:
            verdict_ids = [v for v, _ in to_update]
            node_ids = [n for _, n in to_update]
            conn.execute(
                "UPDATE desk_verdicts SET verified_provenance = TRUE WHERE id = ANY(%s)",
                (verdict_ids,),
            )
            conn.execute(
                """
                UPDATE exploration_nodes
                SET verified_provenance = TRUE,
                    state = 'confirmed',
                    payload = payload || jsonb_build_object('provenance_reason', 'verified')
                WHERE id = ANY(%s)
                """,
                (node_ids,),
            )
            conn.commit()

    return {
        "hours": hours,
        "apply": apply,
        "checked_failed": checked,
        "recovered": recovered,
        "recovery_pct": round(100.0 * recovered / checked, 1) if checked else 0.0,
        "by_desk": {
            d: {
                "checked_failed": checked_by_desk[d],
                "recovered": recovered_by_desk.get(d, 0),
                "recovery_pct": round(100.0 * recovered_by_desk.get(d, 0) / checked_by_desk[d], 1),
            }
            for d in sorted(checked_by_desk.keys())
        },
    }
