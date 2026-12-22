"""Universe Coverage Matrix & Freshness Audit ($0 LLM, pure Postgres).

Audits every active non-ETF company across all 14 enabled specialist desks so no
stock goes untouched or silently ages out:
  - Exact per-desk last review timestamp, age (hours/days), stance & provenance
  - Expected vs. reviewed desk count (respecting Biotech & Crypto conditional desks)
  - Freshness classification: `never` | `stale` (>14d) | `aging` (7-14d) | `fresh` (<=7d)
  - Primary SEC corpus & recent 8-K filing coverage per company
  - Recent real-time SEC filings feed summary
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bfc.db import Database

# Short compact labels for dense matrix badges
DESK_SHORT_LABELS: dict[str, str] = {
    "technicals": "TECH",
    "options_vol": "OPT",
    "short_interest": "SHORT",
    "fundamentals": "FUND",
    "earnings_guidance": "EARN",
    "sentiment_news": "NEWS",
    "bear_critic": "CRITIC",
    "clinical_catalysts": "CLIN",
    "biotech_runway_dilution": "RUNWAY",
    "biotech_smart_money": "BIO13F",
    "binary_event_vol": "BINVOL",
    "crypto_onchain_defi": "ONCHAIN",
    "crypto_perps_funding": "PERPS",
    "crypto_tokenomics_unlocks": "TOKEN",
}


def classify_coverage_freshness(
    *,
    desks_reviewed: int,
    age_hours: float | None,
    fresh_days: float = 7.0,
    stale_days: float = 14.0,
) -> str:
    """Classifies a company's review freshness (`never`, `stale`, `aging`, `fresh`)."""
    if desks_reviewed <= 0 or age_hours is None:
        return "never"
    age_days = float(age_hours) / 24.0
    if age_days > stale_days:
        return "stale"
    if age_days > fresh_days:
        return "aging"
    return "fresh"


def expected_desks_for_company(
    *,
    sector: str | None,
    enabled_desks: list[dict[str, Any]],
) -> list[str]:
    """Determines which enabled desks are expected to cover a given company based on sector."""
    sec = (sector or "").strip()
    is_crypto = sec == "Crypto"
    is_bio = sec in ("Healthcare", "Biotechnology", "Health Care")

    out: list[str] = []
    for d in enabled_desks:
        code = str(d["code"])
        sf = d.get("sector_filter")
        is_crypto_desk = code.startswith("crypto_") or (isinstance(sf, list) and "Crypto" in sf) or str(sf or "") == "Crypto"
        if is_crypto:
            # Crypto receives the 3 native crypto desks + core flow/news/critic desks
            if is_crypto_desk or code in ("technicals", "sentiment_news", "bear_critic"):
                out.append(code)
            continue
        if is_crypto_desk:
            continue
        if sf:
            # Conditional biotech desks apply only to Healthcare/Biotech
            if is_bio:
                out.append(code)
            continue
        out.append(code)
    return out


def fetch_coverage_matrix(db: Database) -> dict[str, Any]:
    """Builds the full Universe Coverage & Freshness Matrix across all active non-ETF names."""
    now_utc = datetime.now(timezone.utc)

    with db.connection() as conn:
        desks = conn.execute(
            """
            SELECT code, name, category, sector_filter, default_weight::float8 AS default_weight
            FROM desk_registry
            WHERE enabled = TRUE AND category <> 'structuring'
            ORDER BY
                CASE WHEN sector_filter IS NULL AND code NOT LIKE 'crypto_%%' THEN 1
                     WHEN code NOT LIKE 'crypto_%%' THEN 2
                     ELSE 3 END,
                code ASC
            """
        ).fetchall()

        companies = conn.execute(
            """
            SELECT c.id, c.ticker, c.name, COALESCE(c.sector, 'Unknown') AS sector,
                   c.cik, c.adv_usd_20d, c.market_cap_usd
            FROM companies c
            WHERE c.is_active = TRUE AND NOT c.is_etf
            ORDER BY COALESCE(c.adv_usd_20d, c.market_cap_usd, 0) DESC, c.ticker ASC
            """
        ).fetchall()

        # Latest verdict EVER per (company_id, desk_code) — never hides stale or aging reviews!
        latest_verdicts = conn.execute(
            """
            SELECT DISTINCT ON (dv.company_id, dv.desk_code)
                   dv.company_id,
                   dv.desk_code,
                   dv.stance,
                   COALESCE(dv.raw_confidence, dv.confidence)::float8 AS confidence,
                   dv.as_of_ts,
                   dv.verified_provenance
            FROM desk_verdicts dv
            JOIN desk_registry dr ON dr.code = dv.desk_code AND dr.enabled = TRUE
            ORDER BY dv.company_id, dv.desk_code, dv.as_of_ts DESC, dv.id DESC
            """
        ).fetchall()

        # SEC filings & 8-K coverage per company
        sec_cov_rows = conn.execute(
            """
            SELECT company_id,
                   COUNT(*) AS filings_count,
                   MAX(filing_date) AS latest_sec_date
            FROM sec_filings
            GROUP BY company_id
            """
        ).fetchall()

        sec_8k_rows = conn.execute(
            """
            SELECT company_id,
                   COUNT(*) AS events_8k_count,
                   MAX(filing_date) AS latest_8k_date
            FROM sec_8k_events
            GROUP BY company_id
            """
        ).fetchall()

        # Latest 15 ingested SEC filings (live poller visibility!)
        recent_filings = conn.execute(
            """
            SELECT c.ticker, c.name AS company_name, c.sector, sf.form_type, sf.filing_date, sf.accession_number,
                   sf.source_url, sf.created_at,
                   e8.event_category, e8.severity_flag, e8.headline
            FROM sec_filings sf
            JOIN companies c ON c.id = sf.company_id
            LEFT JOIN sec_8k_events e8
                   ON e8.company_id = sf.company_id AND e8.accession_number = sf.accession_number
            ORDER BY sf.filing_date DESC, sf.created_at DESC
            LIMIT 15
            """
        ).fetchall()

    desk_list = [dict(d) for d in desks]
    verdicts_by_cid: dict[int, dict[str, dict[str, Any]]] = {}
    for v in latest_verdicts:
        cid = int(v["company_id"])
        ts = v["as_of_ts"]
        age_h = round(max(0.0, (now_utc - ts).total_seconds() / 3600.0), 1) if ts else None
        verdicts_by_cid.setdefault(cid, {})[str(v["desk_code"])] = {
            "stance": int(v["stance"]),
            "confidence": round(float(v["confidence"] or 0.0), 2),
            "as_of_ts": ts.isoformat() if ts else None,
            "age_hours": age_h,
            "verified": bool(v["verified_provenance"]),
        }

    sec_by_cid = {int(r["company_id"]): dict(r) for r in sec_cov_rows}
    e8k_by_cid = {int(r["company_id"]): dict(r) for r in sec_8k_rows}

    # Track per-desk coverage rollups
    desk_eligible_cnt: dict[str, int] = {str(d["code"]): 0 for d in desk_list}
    desk_fresh_cnt: dict[str, int] = {str(d["code"]): 0 for d in desk_list}
    desk_ever_cnt: dict[str, int] = {str(d["code"]): 0 for d in desk_list}
    desk_latest_ts: dict[str, str | None] = {str(d["code"]): None for d in desk_list}

    rows_out: list[dict[str, Any]] = []
    counts = {"fresh": 0, "aging": 0, "stale": 0, "never": 0, "missing_critic": 0, "with_sec": 0}
    global_latest_ts: str | None = None

    for c in companies:
        cid = int(c["id"])
        sec = str(c["sector"] or "Unknown")
        exp_desks = expected_desks_for_company(sector=sec, enabled_desks=desk_list)
        vmap = verdicts_by_cid.get(cid, {})

        reviewed_codes = [dc for dc in exp_desks if dc in vmap]
        fresh_codes = [dc for dc in reviewed_codes if (vmap[dc]["age_hours"] is not None and vmap[dc]["age_hours"] <= 168.0)]
        missing_codes = [dc for dc in exp_desks if dc not in vmap]

        for dc in exp_desks:
            desk_eligible_cnt[dc] = desk_eligible_cnt.get(dc, 0) + 1
            if dc in vmap:
                desk_ever_cnt[dc] = desk_ever_cnt.get(dc, 0) + 1
                ts_s = vmap[dc]["as_of_ts"]
                if ts_s and (desk_latest_ts[dc] is None or ts_s > desk_latest_ts[dc]):
                    desk_latest_ts[dc] = ts_s
                if vmap[dc]["age_hours"] is not None and vmap[dc]["age_hours"] <= 168.0:
                    desk_fresh_cnt[dc] = desk_fresh_cnt.get(dc, 0) + 1

        all_ts = [vmap[dc]["as_of_ts"] for dc in reviewed_codes if vmap[dc].get("as_of_ts")]
        last_ts = max(all_ts) if all_ts else None
        if last_ts and (global_latest_ts is None or last_ts > global_latest_ts):
            global_latest_ts = last_ts

        min_age_h = min((vmap[dc]["age_hours"] for dc in reviewed_codes if vmap[dc]["age_hours"] is not None), default=None)
        status = classify_coverage_freshness(desks_reviewed=len(reviewed_codes), age_hours=min_age_h)
        counts[status] += 1

        has_critic = "bear_critic" in vmap
        if not has_critic:
            counts["missing_critic"] += 1

        s_info = sec_by_cid.get(cid) or {}
        e8_info = e8k_by_cid.get(cid) or {}
        if int(s_info.get("filings_count") or 0) > 0:
            counts["with_sec"] += 1

        rows_out.append(
            {
                "company_id": cid,
                "ticker": c["ticker"],
                "name": c["name"],
                "sector": sec,
                "adv_usd_20d": int(c["adv_usd_20d"] or 0),
                "has_cik": bool(c["cik"]),
                "status": status,
                "expected_desks": exp_desks,
                "expected_count": len(exp_desks),
                "reviewed_count": len(reviewed_codes),
                "fresh_7d_count": len(fresh_codes),
                "missing_desks": missing_codes,
                "coverage_pct": round(100.0 * len(reviewed_codes) / max(1, len(exp_desks)), 1),
                "has_bear_critic": has_critic,
                "last_reviewed_at": last_ts,
                "age_hours": min_age_h,
                "age_days": round(min_age_h / 24.0, 1) if min_age_h is not None else None,
                "desks": {dc: vmap[dc] for dc in reviewed_codes},
                "sec_filings_count": int(s_info.get("filings_count") or 0),
                "latest_sec_date": str(s_info["latest_sec_date"]) if s_info.get("latest_sec_date") else None,
                "events_8k_count": int(e8_info.get("events_8k_count") or 0),
                "latest_8k_date": str(e8_info["latest_8k_date"]) if e8_info.get("latest_8k_date") else None,
            }
        )

    # Default sort: Untouched (`never`) & oldest/stale names FIRST so gaps immediately jump out!
    status_rank = {"never": 0, "stale": 1, "aging": 2, "fresh": 3}
    rows_out.sort(
        key=lambda r: (
            status_rank.get(r["status"], 9),
            r["coverage_pct"],
            -(r["age_hours"] if r["age_hours"] is not None else 1e9),
            -r["adv_usd_20d"],
        )
    )

    per_desk_summary = [
        {
            "code": str(d["code"]),
            "short_label": DESK_SHORT_LABELS.get(str(d["code"]), str(d["code"])[:6].upper()),
            "name": d["name"],
            "eligible": desk_eligible_cnt.get(str(d["code"]), 0),
            "reviewed_ever": desk_ever_cnt.get(str(d["code"]), 0),
            "fresh_7d": desk_fresh_cnt.get(str(d["code"]), 0),
            "fresh_pct": round(
                100.0 * desk_fresh_cnt.get(str(d["code"]), 0) / max(1, desk_eligible_cnt.get(str(d["code"]), 0)), 1
            ),
            "latest_at": desk_latest_ts.get(str(d["code"])),
        }
        for d in desk_list
    ]

    total_u = len(rows_out)
    return {
        "generated_at": now_utc.isoformat(),
        "summary": {
            "total_universe": total_u,
            "fresh_7d": counts["fresh"],
            "aging_7_14d": counts["aging"],
            "stale_14d": counts["stale"],
            "never_reviewed": counts["never"],
            "missing_bear_critic": counts["missing_critic"],
            "with_sec_corpus": counts["with_sec"],
            "fresh_coverage_pct": round(100.0 * counts["fresh"] / max(1, total_u), 1),
            "latest_review_at": global_latest_ts,
        },
        "desks_meta": per_desk_summary,
        "desk_short_labels": DESK_SHORT_LABELS,
        "companies": rows_out,
        "recent_sec_filings": [
            {
                "ticker": r["ticker"],
                "company_name": r["company_name"],
                "sector": r["sector"],
                "form_type": r["form_type"],
                "filing_date": str(r["filing_date"]),
                "accession_number": r["accession_number"],
                "source_url": r["source_url"],
                "ingested_at": r["created_at"].isoformat() if r["created_at"] else None,
                "event_category": r["event_category"],
                "severity_flag": r["severity_flag"],
                "headline": r["headline"],
            }
            for r in recent_filings
        ],
    }
