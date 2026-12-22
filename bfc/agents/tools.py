"""Read-only Security Master & Evidence Packet builder for specialist desks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

from bfc.db import Database
from bfc.provenance import wrap_untrusted_data


@dataclass(frozen=True)
class DeskEvidencePacket:
    formatted_prompt: str
    raw_tool_outputs: list[str]
    primary_snapshot_id: UUID | None


# Strict Information Wall Matrix: partitions evidence by domain so specialist
# desks act as independent alpha signals rather than an echo chamber.
# Only `bear_critic` receives the full cross-domain packet to attack blind spots.
ALL_EVIDENCE_DOMAINS: frozenset[str] = frozenset(
    {
        "price_momentum",
        "recent_bars",
        "intraday_vwap",
        "peer_price",
        "peer_fundamentals",
        "peer_consensus",
        "options_chain",
        "options_surface",
        "events",
        "event_dates_only",
        "financials",
        "refi_profile",
        "sec_filings",
        "sec_diffs",
        "sec_dilution",
        "sec_8k",
        "revenue_segments",
        "debt_wall",
        "fda_patents",
        "consensus_hurdle",
        "bank_call_reports",
        "earnings_history",
        "transcripts",
        "form4",
        "f13",
        "activist_13dg",
        "ftd",
        "finra_short_vol",
        "short_interest_snap",
        "news_snap",
        "fmp_fundamentals",
        "fmp_sentiment",
        "trials_snap",
        "crypto_snap",
        "macro_regime",
        "cot",
        "anti_capitulation",
        "peer_verdicts",
    }
)

DESK_EVIDENCE_DOMAINS: dict[str, frozenset[str]] = {
    # 7 Core Differentiated Desks (strictly partitioned by evidence family)
    "technicals": frozenset(
        {
            "price_momentum",
            "recent_bars",
            "intraday_vwap",
            "peer_price",
            "finra_short_vol",
            "cot",
            "macro_regime",
        }
    ),
    "options_vol": frozenset(
        {
            "options_chain",
            "options_surface",
            "event_dates_only",
            "cot",
        }
    ),
    "short_interest": frozenset(
        {
            "short_interest_snap",
            "ftd",
            "finra_short_vol",
            "form4",
            "f13",
            "activist_13dg",
            "cot",
        }
    ),
    "fundamentals": frozenset(
        {
            "financials",
            "refi_profile",
            "sec_filings",
            "sec_diffs",
            "sec_dilution",
            "sec_8k",
            "revenue_segments",
            "debt_wall",
            "fda_patents",
            "fmp_fundamentals",
            "peer_fundamentals",
            "consensus_hurdle",
        }
    ),
    "earnings_guidance": frozenset(
        {
            "earnings_history",
            "transcripts",
            "events",
            "sec_8k",
            "sec_filings",
            "form4",
            "f13",
            "activist_13dg",
            "fmp_fundamentals",
        }
    ),
    "sentiment_news": frozenset(
        {
            "news_snap",
            "fmp_sentiment",
            "sec_8k",
            "macro_regime",
        }
    ),
    # Bear Critic is the ONLY omniscient cross-domain desk (red-team challenger)
    "bear_critic": ALL_EVIDENCE_DOMAINS,
    # 4 Conditional Healthcare/Biotech Desks
    "clinical_catalysts": frozenset(
        {
            "events",
            "trials_snap",
            "fda_patents",
            "sec_8k",
            "fmp_fundamentals",
        }
    ),
    "biotech_runway_dilution": frozenset(
        {
            "financials",
            "refi_profile",
            "sec_filings",
            "sec_diffs",
            "sec_dilution",
            "sec_8k",
            "debt_wall",
        }
    ),
    "biotech_smart_money": frozenset(
        {
            "form4",
            "f13",
            "activist_13dg",
            "events",
        }
    ),
    "binary_event_vol": frozenset(
        {
            "options_chain",
            "options_surface",
            "events",
            "trials_snap",
        }
    ),
    # Conditional Bank Specialist Desk (fires ONLY on Regional & Diversified Banks)
    "bank_credit_nim": frozenset(
        {
            "bank_call_reports",
            "sec_diffs",
            "sec_8k",
            "sec_filings",
            "form4",
            "f13",
            "macro_regime",
            "consensus_hurdle",
        }
    ),
    # 3 Conditional Crypto Desks
    "crypto_perps_funding": frozenset(
        {
            "price_momentum",
            "crypto_snap",
            "cot",
            "macro_regime",
        }
    ),
    "crypto_onchain_defi": frozenset(
        {
            "crypto_snap",
            "macro_regime",
        }
    ),
    "crypto_tokenomics_unlocks": frozenset(
        {
            "crypto_snap",
            "recent_bars",
        }
    ),
}


def get_allowed_evidence_domains(desk_code: str) -> frozenset[str]:
    """Returns the strict set of allowed evidence domains for a given specialist desk."""
    return DESK_EVIDENCE_DOMAINS.get(desk_code, frozenset({"financials", "events", "news_snap"}))


def slice_vendor_snapshot_for_desk(
    source_vendor: str,
    snapshot_kind: str,
    payload: Any,
    allowed_domains: frozenset[str],
) -> Any | None:
    """Filters a multi-domain vendor snapshot so desks only see keys within their own domain wall."""
    if not isinstance(payload, dict):
        return payload if allowed_domains == ALL_EVIDENCE_DOMAINS else None

    if allowed_domains == ALL_EVIDENCE_DOMAINS:
        return payload

    if snapshot_kind == "option_chain":
        return payload if "options_chain" in allowed_domains else None

    if snapshot_kind == "fundamentals_short_news":
        sliced: dict[str, Any] = {}
        if "ticker" in payload:
            sliced["ticker"] = payload["ticker"]
        if "as_of_utc" in payload:
            sliced["as_of_utc"] = payload["as_of_utc"]
        kept = False
        if "financials" in allowed_domains and payload.get("fundamentals_and_estimates"):
            sliced["fundamentals_and_estimates"] = payload["fundamentals_and_estimates"]
            kept = True
        if "short_interest_snap" in allowed_domains and payload.get("short_interest"):
            sliced["short_interest"] = payload["short_interest"]
            kept = True
        if "news_snap" in allowed_domains and payload.get("recent_news"):
            sliced["recent_news"] = payload["recent_news"]
            kept = True
        return sliced if kept else None

    if snapshot_kind == "fmp_street_intel":
        sliced = {}
        for meta_k in ("ticker", "as_of_date"):
            if meta_k in payload:
                sliced[meta_k] = payload[meta_k]
        kept = False
        if "fmp_fundamentals" in allowed_domains:
            for fk in ("forward_estimates", "fwd_eps_growth_pct", "fwd_rev_growth_pct"):
                if payload.get(fk) is not None:
                    sliced[fk] = payload[fk]
                    kept = True
        if "fmp_sentiment" in allowed_domains:
            for sk in ("analyst_grades", "price_target", "news"):
                if payload.get(sk) is not None:
                    sliced[sk] = payload[sk]
                    kept = True
        return sliced if kept else None

    if snapshot_kind == "filing_excerpt" or source_vendor == "edgar":
        return payload if "sec_filings" in allowed_domains else None

    if snapshot_kind == "trial_record" or source_vendor == "clinicaltrials":
        return payload if "trials_snap" in allowed_domains else None

    if source_vendor == "crypto_free":
        return payload if "crypto_snap" in allowed_domains else None

    if source_vendor == "fred":
        return payload if "macro_regime" in allowed_domains else None

    return None


def build_desk_evidence_packet(
    db: Database,
    *,
    company_id: int,
    desk_code: str,
    exploration_id: int,
) -> DeskEvidencePacket:
    """Assembles bounded, strictly domain-partitioned evidence from PostgreSQL + TimescaleDB.

    Returns both the nonce-framed prompt text AND the exact raw tool output lines
    so `verify_fact_provenance` can check every quote verbatim.
    """
    raw_outputs: list[str] = []
    primary_snap: UUID | None = None
    domains = get_allowed_evidence_domains(desk_code)

    with db.connection() as conn:
        comp = conn.execute(
            """
            SELECT id, ticker, name, cik, sector, industry, market_cap_usd, adv_usd_20d, is_clinical_stage
            FROM companies WHERE id = %s
            """,
            (company_id,),
        ).fetchone()
        if not comp:
            raise ValueError(f"Company id={company_id} not found")

        raw_outputs.append(
            "COMPANY_PROFILE: "
            + json.dumps(comp, default=str, sort_keys=True)
        )

        # Price stats: full momentum/SMA/returns ONLY for price_momentum desks (`technicals`, `bear_critic`, `crypto_perps_funding`);
        # all other desks receive ONLY spot close + realized vol baseline so they cannot echo-chamber on price momentum!
        stats_5y: dict[str, Any] = {}
        hist_closes = conn.execute(
            """
            SELECT ts::date AS d, close::float8 AS close, high::float8 AS high, low::float8 AS low
            FROM market_bars_1m
            WHERE company_id = %s AND ts >= now() - INTERVAL '5 years'
            ORDER BY ts ASC
            """,
            (company_id,),
        ).fetchall()
        if hist_closes:
            closes = [r["close"] for r in hist_closes if r["close"] and r["close"] > 0]
            if closes:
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

                stats_5y = {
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
                }
                if "price_momentum" in domains:
                    raw_outputs.append("MULTI_YEAR_PRICE_STATS: " + json.dumps(stats_5y, sort_keys=True))
                else:
                    spot_ref = {
                        "latest_close": stats_5y["latest_close"],
                        "realized_vol_20d_ann_pct": stats_5y["realized_vol_20d_ann_pct"],
                        "realized_vol_252d_ann_pct": stats_5y["realized_vol_252d_ann_pct"],
                    }
                    raw_outputs.append("SPOT_AND_VOL_REFERENCE: " + json.dumps(spot_ref, sort_keys=True))

        # Dual-Graph Peer Bridge: strictly partitioned so peer consensus NEVER leaks into independent desks!
        if domains & {"peer_price", "peer_fundamentals", "peer_consensus"}:
            relations = conn.execute(
                """
                SELECT r.rel, c2.ticker, c2.name, c2.sector,
                       ROUND(r.confidence::NUMERIC, 3) AS confidence, r.source,
                       b_now.close AS peer_close,
                       CASE WHEN b_20.close > 0 THEN ROUND(((b_now.close / b_20.close) - 1.0) * 100.0, 2) END AS peer_ret_20d_pct,
                       g2.peer_verified_desks,
                       g2.peer_consensus_score,
                       eh.eps_surprise_pct AS peer_last_eps_surp_pct,
                       eh.reported_date AS peer_last_earn_date
                FROM company_relations r
                JOIN companies c2 ON c2.id = r.dst_company_id
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c2.id ORDER BY ts DESC LIMIT 1
                ) b_now ON true
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c2.id AND ts <= now() - INTERVAL '28 days' ORDER BY ts DESC LIMIT 1
                ) b_20 ON true
                LEFT JOIN LATERAL (
                    SELECT COUNT(*)::int AS peer_verified_desks,
                           ROUND(AVG((fv.stance::numeric / 2.0) * COALESCE(fv.raw_confidence, fv.confidence)), 3) AS peer_consensus_score
                    FROM v_latest_fresh_verdicts fv
                    WHERE fv.company_id = c2.id
                ) g2 ON true
                LEFT JOIN LATERAL (
                    SELECT reported_date, eps_surprise_pct
                    FROM earnings_history
                    WHERE company_id = c2.id
                    ORDER BY reported_date DESC LIMIT 1
                ) eh ON true
                WHERE r.src_company_id = %s
                ORDER BY
                    CASE r.rel
                        WHEN 'sector_etf' THEN 1
                        WHEN 'credit_proxy' THEN 2
                        WHEN 'competitor' THEN 3
                        WHEN 'shared_13f_crowding' THEN 4
                        ELSE 5
                    END,
                    r.confidence DESC
                LIMIT 14
                """,
                (company_id,),
            ).fetchall()
            if relations:
                filtered_rels = []
                for rel in relations:
                    d_rel: dict[str, Any] = {
                        "rel": rel["rel"],
                        "ticker": rel["ticker"],
                        "name": rel["name"],
                        "sector": rel["sector"],
                        "confidence": rel["confidence"],
                    }
                    if "peer_price" in domains:
                        d_rel["peer_close"] = rel["peer_close"]
                        d_rel["peer_ret_20d_pct"] = rel["peer_ret_20d_pct"]
                    if "peer_fundamentals" in domains:
                        d_rel["peer_last_eps_surp_pct"] = rel["peer_last_eps_surp_pct"]
                        d_rel["peer_last_earn_date"] = rel["peer_last_earn_date"]
                    if "peer_consensus" in domains:
                        d_rel["peer_verified_desks"] = rel["peer_verified_desks"]
                        d_rel["peer_consensus_score"] = rel["peer_consensus_score"]
                    filtered_rels.append(d_rel)
                raw_outputs.append(
                    "DUAL_GRAPH_PEER_READTHROUGH:\n" + "\n".join(json.dumps(rel, default=str) for rel in filtered_rels)
                )

        # Latest daily price bars (ONLY for price/bars desks)
        if "recent_bars" in domains:
            bars = conn.execute(
                """
                SELECT date_trunc('day', ts) AS day,
                       first(open, ts) AS open,
                       MAX(high) AS high,
                       MIN(low) AS low,
                       last(close, ts) AS close,
                       SUM(volume) AS volume
                FROM market_bars_1m
                WHERE company_id = %s AND ts >= now() - INTERVAL '30 days'
                GROUP BY 1
                ORDER BY 1 DESC
                LIMIT 10
                """,
                (company_id,),
            ).fetchall()
            if bars:
                raw_outputs.append("RECENT_DAILY_BARS:\n" + "\n".join(json.dumps(b, default=str) for b in bars))

        # Latest options chain summary (strictly options_chain domain)
        if "options_chain" in domains:
            opt_summary = conn.execute(
                """
                SELECT expiry_date, option_right,
                       COUNT(*) AS contracts,
                       SUM(volume) AS total_volume,
                       SUM(open_interest) AS total_oi,
                       ROUND(AVG(iv)::NUMERIC, 4) AS avg_iv,
                       ROUND(AVG(CASE WHEN ask > 0 THEN (ask - bid) / ask END)::NUMERIC, 4) AS avg_spread_pct
                FROM options_chain_snapshots
                WHERE company_id = %s AND ts >= now() - INTERVAL '48 hours'
                GROUP BY expiry_date, option_right
                ORDER BY expiry_date ASC
                LIMIT 12
                """,
                (company_id,),
            ).fetchall()
            if opt_summary:
                raw_outputs.append(
                    "OPTIONS_CHAIN_SUMMARY:\n" + "\n".join(json.dumps(o, default=str) for o in opt_summary)
                )

        # Upcoming catalysts & filings (full for events desks; dates/is_binary only for options_vol)
        if "events" in domains or "event_dates_only" in domains:
            events = conn.execute(
                """
                SELECT event_type, title, event_date, is_binary, external_id, payload
                FROM corporate_events
                WHERE company_id = %s
                  AND (event_date IS NULL OR event_date >= CURRENT_DATE - INTERVAL '30 days')
                ORDER BY event_date ASC NULLS LAST
                LIMIT 15
                """,
                (company_id,),
            ).fetchall()
            if events:
                if "events" in domains:
                    raw_outputs.append("CORPORATE_EVENTS:\n" + "\n".join(json.dumps(e, default=str) for e in events))
                else:
                    ev_dates = [
                        {"event_type": e["event_type"], "event_date": e["event_date"], "is_binary": e["is_binary"]}
                        for e in events
                    ]
                    raw_outputs.append("UPCOMING_EVENT_DATES:\n" + "\n".join(json.dumps(e, default=str) for e in ev_dates))

        # 5-Year Quarterly Financial Statement History (strictly financials domain)
        if "financials" in domains:
            fin_rows = conn.execute(
                """
                SELECT period_end, fiscal_period, form_type,
                       revenue_usd, gross_profit_usd, operating_income_usd, rd_expense_usd,
                       net_income_usd, eps_diluted, cash_usd, total_debt_usd,
                       operating_cf_usd, free_cash_flow_usd, shares_diluted
                FROM company_financials
                WHERE company_id = %s
                ORDER BY period_end DESC
                LIMIT 8
                """,
                (company_id,),
            ).fetchall()
            if fin_rows:
                raw_outputs.append(
                    "QUARTERLY_FINANCIALS_HISTORY:\n" + "\n".join(json.dumps(f, default=str) for f in fin_rows)
                )

        # Parsed SEC Form 4 Insider Open-Market Buys & Sells (strictly form4 domain)
        if "form4" in domains:
            insider_rows = conn.execute(
                """
                SELECT transaction_date, insider_name, insider_title, tx_code,
                       shares, price_usd, dollar_value_usd, is_10b5_1
                FROM insider_transactions
                WHERE company_id = %s
                ORDER BY transaction_date DESC NULLS LAST, id DESC
                LIMIT 12
                """,
                (company_id,),
            ).fetchall()
            if insider_rows:
                raw_outputs.append(
                    "FORM4_INSIDER_TRANSACTIONS:\n" + "\n".join(json.dumps(r, default=str) for r in insider_rows)
                )

        # Elite Specialist & Institutional 13F-HR Smart Money Positions (strictly f13 domain)
        if "f13" in domains:
            f13_rows = conn.execute(
                """
                SELECT DISTINCT ON (fund_cik, put_call)
                       fund_name, fund_style, report_date, value_usd, shares,
                       put_call, pct_of_fund, qoq_shares_pct, position_action
                FROM institutional_holdings_13f
                WHERE company_id = %s
                ORDER BY fund_cik, put_call, report_date DESC
                LIMIT 12
                """,
                (company_id,),
            ).fetchall()
            if f13_rows:
                raw_outputs.append(
                    "ELITE_13F_SMART_MONEY:\n" + "\n".join(json.dumps(h, default=str) for h in f13_rows)
                )

        # Full-Text SEC 10-K / 10-Q / 8-K Extracted Sections (strictly sec_filings domain)
        if "sec_filings" in domains:
            filings = conn.execute(
                """
                SELECT DISTINCT ON (form_type)
                       form_type, filing_date, accession_number, sha256, sections
                FROM sec_filings
                WHERE company_id = %s
                ORDER BY form_type, filing_date DESC
                """,
                (company_id,),
            ).fetchall()
            for fl in filings:
                sec_map = fl["sections"] or {}
                excerpt = ""
                for pref_key in ("mda", "headline_items", "liquidity_debt", "customer_concentration", "risk_factors", "excerpt"):
                    if pref_key in sec_map:
                        excerpt = f"{pref_key}: {str(sec_map[pref_key])[:1400]}"
                        break
                if excerpt:
                    raw_outputs.append(
                        f"SEC_FILING[{fl['form_type']}:{fl['filing_date']}:sha256={fl['sha256'][:12]}]: {excerpt}"
                    )

        # Latest immutable evidence snapshot per (vendor, kind) — always record primary_snap for Graph 1 lineage,
        # but strictly slice/gate payload contents by desk information wall!
        snaps = conn.execute(
            """
            SELECT DISTINCT ON (source_vendor, snapshot_kind)
                   id, source_vendor, snapshot_kind, as_of_ts, payload
            FROM evidence_snapshots
            WHERE company_id = %s
               OR (company_id IS NULL AND source_vendor = 'fred')
               OR (company_id IS NULL AND source_vendor = 'crypto_free' AND %s = 'Crypto')
            ORDER BY source_vendor, snapshot_kind, as_of_ts DESC
            """,
            (company_id, comp["sector"] or ""),
        ).fetchall()
        for s in snaps:
            if primary_snap is None and s["source_vendor"] not in ("fred",):
                primary_snap = s["id"]
            # Avoid duplicating fmp_street_intel (handled cleanly via domain slicing below)
            if s["snapshot_kind"] == "fmp_street_intel":
                continue
            sliced = slice_vendor_snapshot_for_desk(
                str(s["source_vendor"] or ""),
                str(s["snapshot_kind"] or ""),
                s["payload"],
                domains,
            )
            if sliced:
                raw_outputs.append(
                    f"SNAPSHOT[{s['source_vendor']}:{s['snapshot_kind']}:{s['id']}]: "
                    + json.dumps(sliced, default=str, sort_keys=True)[:3500]
                )

        # SEC QoQ "Lazy Prices" Filing Diffs & Biotech/Corp S-3/424B5 Dilution Radar
        if "sec_diffs" in domains or "sec_dilution" in domains:
            try:
                if "sec_diffs" in domains:
                    diff_row = conn.execute(
                        """
                        SELECT form_type, new_filing_date, prev_filing_date,
                               cosine_similarity::float8 AS cosine_sim,
                               novelty_score::float8 AS novelty_score,
                               risk_factors_novelty::float8 AS risk_factors_novelty,
                               mda_novelty::float8 AS mda_novelty,
                               risk_word_delta, dilution_flag,
                               risk_term_deltas, section_diffs, added_excerpts
                        FROM sec_filing_diffs
                        WHERE company_id = %s
                        ORDER BY new_filing_date DESC
                        LIMIT 1
                        """,
                        (company_id,),
                    ).fetchone()
                    if diff_row:
                        raw_outputs.append("SEC_QOQ_FILING_DIFF: " + json.dumps(dict(diff_row), default=str, sort_keys=True)[:2600])

                if "sec_dilution" in domains:
                    dil_rows = conn.execute(
                        """
                        SELECT form_type, filing_date, offering_usd::float8 AS offering_usd,
                               is_atm_program, is_shelf_reg, is_earnings_8k, headline_summary
                        FROM sec_dilution_filings
                        WHERE company_id = %s
                        ORDER BY filing_date DESC
                        LIMIT 4
                        """,
                        (company_id,),
                    ).fetchall()
                    if dil_rows:
                        raw_outputs.append(
                            "SEC_DILUTION_AND_8K_FEED:\n" + "\n".join(json.dumps(dict(r), default=str) for r in dil_rows)
                        )
            except Exception:  # noqa: BLE001
                pass

        # Daily Options Surface Analytics (strictly options_surface domain)
        if "options_surface" in domains:
            try:
                surf = conn.execute(
                    """
                    SELECT trade_date, iv30::float8 AS iv30, iv60::float8 AS iv60,
                           term_slope::float8 AS term_slope, skew_25d::float8 AS skew_25d,
                           iv_rank_252d::float8 AS iv_rank_252d,
                           put_call_vol_ratio::float8 AS put_call_vol_ratio,
                           uoa_score::float8 AS uoa_score, unusual_contracts_json
                    FROM options_surface_daily
                    WHERE company_id = %s
                    ORDER BY trade_date DESC
                    LIMIT 1
                    """,
                    (company_id,),
                ).fetchone()
                if surf:
                    surf_d = dict(surf)
                    uoa = surf_d.get("unusual_contracts_json")
                    if isinstance(uoa, list) and len(uoa) > 5:
                        surf_d["unusual_contracts_json"] = uoa[:5]
                    raw_outputs.append("OPTIONS_SURFACE_IV_UOA: " + json.dumps(surf_d, default=str, sort_keys=True))
            except Exception:  # noqa: BLE001
                pass

        # Official SEC Fails-to-Deliver (strictly ftd domain)
        if "ftd" in domains:
            try:
                ftd_rows = conn.execute(
                    """
                    SELECT settlement_date, quantity, price::float8 AS price,
                           dollar_value_usd::float8 AS dollar_value_usd,
                           ftd_zscore_60d::float8 AS ftd_zscore_60d
                    FROM sec_fails_to_deliver
                    WHERE company_id = %s
                    ORDER BY settlement_date DESC
                    LIMIT 6
                    """,
                    (company_id,),
                ).fetchall()
                if ftd_rows:
                    raw_outputs.append(
                        "SEC_FAILS_TO_DELIVER:\n" + "\n".join(json.dumps(dict(r), default=str) for r in ftd_rows)
                    )
            except Exception:  # noqa: BLE001
                pass

        # Historical Earnings Surprises (strictly earnings_history domain)
        if "earnings_history" in domains:
            try:
                eh_rows = conn.execute(
                    """
                    SELECT reported_date, fiscal_quarter, eps_actual::float8 AS eps_actual,
                           eps_estimate::float8 AS eps_estimate,
                           eps_surprise_pct::float8 AS eps_surprise_pct,
                           rev_surprise_pct::float8 AS rev_surprise_pct, beat_streak
                    FROM earnings_history
                    WHERE company_id = %s
                    ORDER BY reported_date DESC
                    LIMIT 6
                    """,
                    (company_id,),
                ).fetchall()
                if eh_rows:
                    raw_outputs.append(
                        "EARNINGS_SURPRISE_HISTORY:\n" + "\n".join(json.dumps(dict(r), default=str) for r in eh_rows)
                    )
            except Exception:  # noqa: BLE001
                pass

        # Earnings Call Transcripts (strictly transcripts domain)
        if "transcripts" in domains:
            try:
                tr_rows = conn.execute(
                    """
                    SELECT fiscal_year, fiscal_quarter, report_date,
                           tone_score::float8 AS tone_score, guidance_raised_flag,
                           uncertainty_hits, key_quotes_json,
                           left(transcript_text, 1600) AS opening_excerpt
                    FROM earnings_transcripts
                    WHERE company_id = %s
                    ORDER BY fiscal_year DESC, fiscal_quarter DESC
                    LIMIT 2
                    """,
                    (company_id,),
                ).fetchall()
                if tr_rows:
                    raw_outputs.append(
                        "EARNINGS_CALL_TRANSCRIPTS:\n" + "\n".join(json.dumps(dict(r), default=str) for r in tr_rows)
                    )
            except Exception:  # noqa: BLE001
                pass

        # SEC Schedule 13D/13G Activist & >5% Stake Filings (strictly activist_13dg domain)
        if "activist_13dg" in domains:
            try:
                act_rows = conn.execute(
                    """
                    SELECT form_type, filing_date, filer_name, ownership_pct::float8 AS ownership_pct,
                           is_activist, headline_summary
                    FROM activist_filings_13dg
                    WHERE company_id = %s
                    ORDER BY filing_date DESC
                    LIMIT 5
                    """,
                    (company_id,),
                ).fetchall()
                if act_rows:
                    raw_outputs.append(
                        "SEC_13D_13G_ACTIVIST_STAKES:\n" + "\n".join(json.dumps(dict(r), default=str) for r in act_rows)
                    )
            except Exception:  # noqa: BLE001
                pass

        # Latest 20Y FRED Macro Regime (strictly macro_regime or anti_capitulation domains)
        macro_cap_idx = 0.0
        macro_spread_phase = "calm"
        if "macro_regime" in domains or "anti_capitulation" in domains:
            try:
                mr = conn.execute(
                    """
                    SELECT obs_date, regime_label, yield_curve_10y2y, hy_oas_pct,
                           hy_oas_chg_20d, hy_oas_chg_60d, hy_oas_1y_peak, hy_oas_off_peak,
                           spread_phase, capitulation_index, vix, fed_funds, nfci, dgs10, summary
                    FROM macro_regime_daily
                    ORDER BY obs_date DESC
                    LIMIT 1
                    """
                ).fetchone()
                if mr:
                    macro_cap_idx = float(mr.get("capitulation_index") or 0.0)
                    macro_spread_phase = str(mr.get("spread_phase") or "calm")
                    if "macro_regime" in domains:
                        raw_outputs.append("MACRO_REGIME_STATE: " + json.dumps(dict(mr), default=str, sort_keys=True))
                if "macro_regime" in domains:
                    from bfc.ops.macro_strategist import (
                        fetch_latest_macro_strategist_brief,
                        format_macro_context_for_stock,
                    )

                    mb = fetch_latest_macro_strategist_brief(conn)
                    us_pct_val = None
                    refi_sc_val = None
                    if desk_code == "bear_critic":
                        g_row = conn.execute(
                            "SELECT us_pct::float8 AS us_pct FROM company_revenue_segments WHERE company_id = %s AND segment_type = 'geographic' ORDER BY period_date DESC LIMIT 1",
                            (company_id,),
                        ).fetchone()
                        us_pct_val = g_row["us_pct"] if g_row else None
                        rf_row = conn.execute(
                            "SELECT refi_risk_score::float8 AS sc FROM company_refi_profiles WHERE company_id = %s",
                            (company_id,),
                        ).fetchone()
                        refi_sc_val = rf_row["sc"] if rf_row else None
                    m_ctx = format_macro_context_for_stock(
                        mb, sector=comp.get("sector"), us_pct=us_pct_val, refi_risk_score=refi_sc_val
                    )
                    raw_outputs.append("MACRO_STRATEGIST_OVERLAY: " + json.dumps(m_ctx, default=str, sort_keys=True))
            except Exception:  # noqa: BLE001
                pass

        # Company-Specific Refinancing & Balance-Sheet Credit Sensitivity Profile (strictly refi_profile domain)
        if "refi_profile" in domains:
            try:
                refi = conn.execute(
                    """
                    SELECT cash_usd::float8 AS cash_usd, total_debt_usd::float8 AS total_debt_usd,
                           net_debt_usd::float8 AS net_debt_usd, ttm_opinc_usd::float8 AS ttm_opinc_usd,
                           ttm_fcf_usd::float8 AS ttm_fcf_usd, cash_to_debt_ratio::float8 AS cash_to_debt_ratio,
                           net_debt_to_opinc::float8 AS net_debt_to_opinc, fcf_to_debt_ratio::float8 AS fcf_to_debt_ratio,
                           has_active_shelf_or_atm, refi_risk_score::float8 AS refi_risk_score,
                           refi_tier, credit_spread_note
                    FROM company_refi_profiles
                    WHERE company_id = %s
                    """,
                    (company_id,),
                ).fetchone()
                if refi:
                    raw_outputs.append("COMPANY_REFI_AND_CREDIT_PROFILE: " + json.dumps(dict(refi), default=str, sort_keys=True))
            except Exception:  # noqa: BLE001
                pass

        # Anti-Capitulation Guardrail (bear_critic red-team & macro/price desks only)
        anti_cap_block = ""
        if "anti_capitulation" in domains or "price_momentum" in domains:
            try:
                from bfc.ops.credit_context import evaluate_anti_capitulation_guardrail

                pct_200 = stats_5y.get("pct_vs_sma200") if stats_5y else None
                ret_1m = stats_5y.get("ret_1m_pct") if stats_5y else None
                guard = evaluate_anti_capitulation_guardrail(
                    capitulation_index=macro_cap_idx,
                    spread_phase=macro_spread_phase,
                    stock_pct_vs_sma200=pct_200,
                    stock_ret_1m_pct=ret_1m,
                )
                if guard["triggered"]:
                    anti_cap_block = (
                        "\nANTI-CAPITULATION / CONTRARIAN RISK CHECK (" + guard["level"].upper() + "):\n"
                        + "\n".join(f"- {r}" for r in guard["reasons"])
                        + "\n- Do NOT blindly extrapolate wide credit spreads or recent selloffs into a max-bearish call "
                        "if bad news is already priced in or spreads are healing off peak; weigh company-specific refi risk "
                        "and asymmetric bounce risk before assigning high bearish conviction.\n"
                    )
            except Exception:  # noqa: BLE001
                anti_cap_block = ""

        # Hourly Intraday VWAP & Microstructure Context (strictly intraday_vwap domain)
        if "intraday_vwap" in domains:
            try:
                h_stats = conn.execute(
                    """
                    WITH recent AS (
                        SELECT ts, close::float8 AS close, high::float8 AS high,
                               low::float8 AS low, volume, vwap::float8 AS vwap
                        FROM market_bars_1h
                        WHERE company_id = %s AND ts >= now() - INTERVAL '10 days'
                        ORDER BY ts DESC
                        LIMIT 40
                    )
                    SELECT count(*) AS bars_1h_count,
                           (SELECT close FROM recent ORDER BY ts DESC LIMIT 1) AS latest_1h_close,
                           ROUND(AVG(vwap)::numeric, 4)::float8 AS avg_vwap_10d,
                           MAX(high) AS high_10d_1h,
                           MIN(low) AS low_10d_1h
                    FROM recent
                    """,
                    (company_id,),
                ).fetchone()
                if h_stats and int(h_stats["bars_1h_count"] or 0) >= 5:
                    d_hs = dict(h_stats)
                    if d_hs.get("latest_1h_close") and d_hs.get("avg_vwap_10d"):
                        d_hs["pct_vs_10d_vwap"] = round(
                            ((d_hs["latest_1h_close"] / d_hs["avg_vwap_10d"]) - 1.0) * 100.0, 2
                        )
                    raw_outputs.append("INTRADAY_1H_VWAP_STATS: " + json.dumps(d_hs, default=str, sort_keys=True))
            except Exception:  # noqa: BLE001
                pass

        # FMP Street Intelligence (strictly sliced: forward estimates for fundamentals/earnings; grades/PT/news for sentiment!)
        if "fmp_fundamentals" in domains or "fmp_sentiment" in domains:
            try:
                fmp_snap = conn.execute(
                    """
                    SELECT payload, as_of_ts::date AS d
                    FROM evidence_snapshots
                    WHERE company_id = %s AND snapshot_kind = 'fmp_street_intel'
                    ORDER BY as_of_ts DESC
                    LIMIT 1
                    """,
                    (company_id,),
                ).fetchone()
                if fmp_snap and fmp_snap["payload"]:
                    sliced_fmp = slice_vendor_snapshot_for_desk(
                        "fmp_stable", "fmp_street_intel", fmp_snap["payload"], domains
                    )
                    if sliced_fmp:
                        raw_outputs.append(
                            f"FMP_STREET_INTEL ({fmp_snap['d']}): "
                            + json.dumps(sliced_fmp, default=str, sort_keys=True)
                        )
            except Exception:  # noqa: BLE001
                pass

        # --- TIER-1 ALPHA DATASETS (SEC 8-K, FDA Orange Book, FINRA Short Vol, CFTC COT, Segments & Debt Wall) ---
        if "sec_8k" in domains:
            try:
                e8k = conn.execute(
                    """
                    SELECT filing_date, event_category, severity_flag, items_json, headline, left(excerpt, 240) AS excerpt
                    FROM sec_8k_events
                    WHERE company_id = %s
                    ORDER BY filing_date DESC
                    LIMIT 5
                    """,
                    (company_id,),
                ).fetchall()
                if e8k:
                    raw_outputs.append(
                        "SEC_8K_MATERIAL_EVENTS:\n" + "\n".join(json.dumps(dict(r), default=str) for r in e8k)
                    )
            except Exception:  # noqa: BLE001
                pass

        if "fda_patents" in domains and str(comp["sector"] or "") in ("Healthcare", "Biotechnology", "Health Care"):
            try:
                cliffs = conn.execute(
                    """
                    SELECT drug_name, active_ingredient, earliest_patent_expiry,
                           latest_patent_expiry, exclusivity_expiry, patent_count
                    FROM fda_patent_cliffs
                    WHERE company_id = %s
                    ORDER BY earliest_patent_expiry ASC NULLS LAST
                    LIMIT 6
                    """,
                    (company_id,),
                ).fetchall()
                if cliffs:
                    raw_outputs.append(
                        "FDA_ORANGE_BOOK_PATENT_CLIFFS:\n" + "\n".join(json.dumps(dict(r), default=str) for r in cliffs)
                    )
            except Exception:  # noqa: BLE001
                pass

        if "finra_short_vol" in domains:
            try:
                shv = conn.execute(
                    """
                    SELECT trade_date, short_volume, total_volume,
                           short_vol_ratio_pct::float8 AS short_vol_ratio_pct,
                           ratio_20d_avg::float8 AS ratio_20d_avg,
                           ratio_zscore::float8 AS ratio_zscore
                    FROM finra_short_volume_daily
                    WHERE company_id = %s
                    ORDER BY trade_date DESC
                    LIMIT 5
                    """,
                    (company_id,),
                ).fetchall()
                if shv:
                    raw_outputs.append(
                        "FINRA_SHORT_VOLUME_TREND:\n" + "\n".join(json.dumps(dict(r), default=str) for r in shv)
                    )
            except Exception:  # noqa: BLE001
                pass

        if "cot" in domains:
            try:
                cot = conn.execute(
                    """
                    SELECT DISTINCT ON (symbol_alias)
                           symbol_alias, asset_class, report_date,
                           lev_money_net, open_interest,
                           net_pct_oi::float8 AS net_pct_oi,
                           lev_net_3y_pctile::float8 AS lev_net_3y_pctile
                    FROM cftc_cot_weekly
                    ORDER BY symbol_alias, report_date DESC
                    """
                ).fetchall()
                if cot:
                    raw_outputs.append(
                        "CFTC_COT_MACRO_POSITIONING (0=max short/capitulation, 100=max long/crowded):\n"
                        + "\n".join(json.dumps(dict(r), default=str) for r in cot)
                    )
            except Exception:  # noqa: BLE001
                pass

        if "revenue_segments" in domains or "debt_wall" in domains:
            try:
                if "revenue_segments" in domains:
                    segs = conn.execute(
                        """
                        SELECT DISTINCT ON (segment_type)
                               segment_type, period_date, total_revenue_usd::float8 AS total_revenue_usd,
                               china_pct::float8 AS china_pct, us_pct::float8 AS us_pct,
                               top_segment_name, top_segment_pct::float8 AS top_segment_pct,
                               segments_json->'pct' AS mix_pct
                        FROM company_revenue_segments
                        WHERE company_id = %s
                        ORDER BY segment_type, period_date DESC
                        """,
                        (company_id,),
                    ).fetchall()
                    if segs:
                        raw_outputs.append(
                            "REVENUE_SEGMENTS_AND_GEO:\n" + "\n".join(json.dumps(dict(r), default=str) for r in segs)
                        )
                if "debt_wall" in domains:
                    dwall = conn.execute(
                        """
                        SELECT filing_date, total_scheduled_usd::float8 AS total_scheduled_usd,
                               due_12m_usd::float8 AS due_12m_usd,
                               due_24m_usd::float8 AS due_24m_usd,
                               due_36m_usd::float8 AS due_36m_usd,
                               pct_due_within_24m::float8 AS pct_due_within_24m,
                               near_term_wall_flag, maturity_schedule_json
                        FROM company_debt_maturity_wall
                        WHERE company_id = %s
                        """,
                        (company_id,),
                    ).fetchone()
                    if dwall:
                        raw_outputs.append("DEBT_MATURITY_WALL_10K: " + json.dumps(dict(dwall), default=str))
            except Exception:  # noqa: BLE001
                pass

        # Expectations Investing: Deterministic Consensus Hurdle Bridge & Industry Bottoms-Up KPIs
        if "consensus_hurdle" in domains:
            try:
                from bfc.ops.consensus_hurdle import build_company_consensus_hurdle

                hurdle = build_company_consensus_hurdle(conn, company_id)
                if hurdle:
                    raw_outputs.append(
                        "CONSENSUS_HURDLE_AND_BOTTOMS_UP_KPIS: "
                        + json.dumps(hurdle, default=str, sort_keys=True)[:3400]
                    )
            except Exception:  # noqa: BLE001
                pass

        # Official FDIC Call Report Telemetry (for US Regional & Diversified Banks)
        if "bank_call_reports" in domains:
            try:
                brows = conn.execute(
                    """
                    SELECT b.report_date, b.fdic_cert,
                           ROUND(b.assets_usd / 1e9, 2)::float8 AS assets_b,
                           ROUND(b.deposits_usd / 1e9, 2)::float8 AS deposits_b,
                           b.uninsured_dep_pct::float8 AS uninsured_dep_pct,
                           b.loan_to_dep_pct::float8 AS loan_to_dep_pct,
                           ROUND(b.tce_usd / 1e9, 2)::float8 AS tce_b,
                           b.tce_usd::float8 AS tce_usd,
                           b.nim_pct::float8 AS nim_pct,
                           b.roa_pct::float8 AS roa_pct,
                           b.roe_pct::float8 AS roe_pct,
                           b.rotce_pct::float8 AS rotce_pct,
                           b.efficiency_ratio_pct::float8 AS efficiency_ratio_pct,
                           b.cet1_pct::float8 AS cet1_pct,
                           b.tier1_leverage_pct::float8 AS tier1_leverage_pct,
                           b.npl_pct::float8 AS npl_pct,
                           b.nco_pct::float8 AS nco_pct,
                           b.reserve_coverage_pct::float8 AS reserve_coverage_pct,
                           b.cre_to_tier1_pct::float8 AS cre_to_tier1_pct,
                           b.cre_to_loans_pct::float8 AS cre_to_loans_pct,
                           b.securities_to_assets_pct::float8 AS securities_to_assets_pct
                    FROM bank_call_report_quarterly b
                    WHERE b.company_id = %s
                    ORDER BY b.report_date DESC
                    LIMIT 6
                    """,
                    (company_id,),
                ).fetchall()
                if brows:
                    from bfc.ingest.fdic_banks import score_bank_call_report

                    mcap = float(comp.get("market_cap_usd") or 0) or None
                    bscore = score_bank_call_report(
                        brows[0],
                        brows[1] if len(brows) > 1 else None,
                        market_cap_usd=mcap,
                    )
                    compact_q = [
                        {k: v for k, v in dict(r).items() if k != "tce_usd" and v is not None}
                        for r in brows[:4]
                    ]
                    raw_outputs.append(
                        "FDIC_CALL_REPORT_QUARTERLY_TELEMETRY (Official FFIEC/FDIC Regulatory Filings — 300% CRE/T1 = Fed watch line):\n"
                        + json.dumps({"summary": bscore, "recent_quarters": compact_q}, default=str)
                    )
            except Exception:  # noqa: BLE001
                pass

        # Post-mortem prompt injection is disabled by default (audit hardening: avoids n=10 recency bias/prompt drift).
        # Postmortems remain persisted in `desk_postmortems` as a human-auditable archive; opt-in via BFC_POSTMORTEM_INJECTION=true.
        lessons_block = ""
        try:
            import os as _os

            if _os.getenv("BFC_POSTMORTEM_INJECTION", "").strip().lower() in ("1", "true", "yes"):
                from bfc.ops.learning import fetch_relevant_lessons

                lessons = fetch_relevant_lessons(
                    conn, desk_code=desk_code, company_id=company_id, sector=comp["sector"], limit=3
                )
                if lessons:
                    lines = [
                        f"- [{l['lesson_date']} {l['ticker']} {l['outcome_kind']} {l['realized_dir_return_pct']:+.1f}%] {l['lesson_rule']}"
                        for l in lessons
                    ]
                    lessons_block = (
                        "\nSELF-IMPROVEMENT MEMORY (lessons learned from prior calls by this desk — apply these checks):\n"
                        + "\n".join(lines)
                        + "\n"
                    )
        except Exception:  # noqa: BLE001
            lessons_block = ""

        # Bear Critic gets visibility into other desks' fresh verdicts so it can actively falsify them
        if desk_code == "bear_critic":
            peer_verdicts = conn.execute(
                """
                SELECT desk_code, stance, confidence, invalidation_rule, summary
                FROM v_latest_fresh_verdicts
                WHERE company_id = %s AND desk_code <> 'bear_critic'
                ORDER BY desk_code
                """,
                (company_id,),
            ).fetchall()
            if peer_verdicts:
                raw_outputs.append(
                    "PEER_DESK_VERDICTS_TO_CHALLENGE:\n"
                    + "\n".join(json.dumps(v, default=str) for v in peer_verdicts)
                )

    if anti_cap_block.strip():
        raw_outputs.append(anti_cap_block.strip())

    combined = "\n\n".join(raw_outputs)
    framed, _ = wrap_untrusted_data(f"{comp['ticker']}_{desk_code}_exp{exploration_id}", combined)
    user_prompt = (
        f"Analyze {comp['ticker']} ({comp['name']}) for desk `{desk_code}`.\n"
        f"Quote verbatim evidence lines from the packet below in `evidence_quotes`.\n"
        f"{lessons_block}{anti_cap_block}\n"
        f"{framed}"
    )
    return DeskEvidencePacket(
        formatted_prompt=user_prompt,
        raw_tool_outputs=raw_outputs,
        primary_snapshot_id=primary_snap,
    )
