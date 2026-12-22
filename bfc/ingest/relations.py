"""Security Master Relationship Graph Builder (`company_relations`).

Populates institutional Graph-1 edges across the entire Security Master:
  1. `sector_etf`   — maps each equity to its canonical sector/thematic benchmark ETF
  2. `credit_proxy` — maps clinical/small-cap names to HYG and large-cap IG names to LQD
  3. `peer`         — top-5 5-year daily return correlation peers computed from TimescaleDB
  4. `competitor`   — top-3 same-industry highest-ADV competitors
"""

from __future__ import annotations

import logging
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ingest.relations")

SECTOR_TO_ETFS: dict[str, list[str]] = {
    "Information Technology": ["XLK", "QQQ"],
    "Technology": ["XLK", "QQQ"],
    "Semiconductors": ["SMH", "XLK"],
    "Healthcare": ["XLV", "XBI"],
    "Health Care": ["XLV", "XBI"],
    "Biotechnology": ["XBI", "IBB", "XLV"],
    "Financials": ["XLF"],
    "Financial Services": ["XLF"],
    "Energy": ["XLE"],
    "Industrials": ["XLI"],
    "Consumer Discretionary": ["XLY"],
    "Consumer Cyclical": ["XLY"],
    "Consumer Staples": ["XLP"],
    "Consumer Defensive": ["XLP"],
    "Communication Services": ["XLC", "QQQ"],
    "Utilities": ["XLU"],
    "Materials": ["XLB"],
    "Basic Materials": ["XLB"],
    "Real Estate": ["XLRE"],
}


class GraphRelationsBuilder:
    """Builds and refreshes `company_relations` edges in the Security Master Graph."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def build_all(self, min_corr: float = 0.45, top_k_peers: int = 5) -> dict[str, int]:
        """Populates sector_etf, credit_proxy, competitor, 5Y correlated peer, and elite 13F crowding edges."""
        etf_edges = self._build_sector_and_credit_links()
        comp_edges = self._build_industry_competitors()
        peer_edges = self._build_correlation_peers(min_corr=min_corr, top_k=top_k_peers)
        crowd_edges = self._build_shared_13f_crowding(min_shared_funds=3, top_k=5)
        summary = {
            "sector_and_credit_edges": etf_edges,
            "industry_competitor_edges": comp_edges,
            "correlated_peer_edges": peer_edges,
            "shared_13f_crowding_edges": crowd_edges,
            "total_upserted": etf_edges + comp_edges + peer_edges + crowd_edges,
        }
        log.info("Security Master relation graph built: %s", summary)
        return summary

    def _build_sector_and_credit_links(self) -> int:
        with self._db.connection() as conn:
            etf_rows = conn.execute(
                "SELECT id, ticker FROM companies WHERE is_active AND is_etf"
            ).fetchall()
            etf_id = {r["ticker"].upper(): r["id"] for r in etf_rows}

            equities = conn.execute(
                """
                SELECT id, ticker, sector, industry, is_clinical_stage, adv_usd_20d, market_cap_usd
                FROM companies
                WHERE is_active AND NOT is_etf
                """
            ).fetchall()

            rows: list[tuple[Any, ...]] = []
            for eq in equities:
                cid = eq["id"]
                sector = (eq["sector"] or "").strip()
                industry = (eq["industry"] or "").lower()

                etf_tickers = list(SECTOR_TO_ETFS.get(sector, ["SPY"]))
                if "semiconductor" in industry and "SMH" not in etf_tickers:
                    etf_tickers.insert(0, "SMH")
                if ("biotech" in industry or eq["is_clinical_stage"]) and "XBI" not in etf_tickers:
                    etf_tickers.insert(0, "XBI")

                linked_any = False
                for etf_sym in etf_tickers:
                    dst = etf_id.get(etf_sym)
                    if dst and dst != cid:
                        rows.append((cid, dst, "sector_etf", 0.950, "sector_etf_map"))
                        linked_any = True
                if not linked_any and "SPY" in etf_id and etf_id["SPY"] != cid:
                    rows.append((cid, etf_id["SPY"], "sector_etf", 0.850, "sector_etf_map"))

                # Credit bellwether proxy: clinical-stage / lower-ADV -> HYG, large liquid -> LQD
                adv = int(eq["adv_usd_20d"] or 0)
                is_hy = bool(eq["is_clinical_stage"]) or adv < 75_000_000
                proxy_sym = "HYG" if is_hy else "LQD"
                if proxy_sym in etf_id and etf_id[proxy_sym] != cid:
                    rows.append((cid, etf_id[proxy_sym], "credit_proxy", 0.850, "credit_tier_map"))

            if rows:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO company_relations (src_company_id, dst_company_id, rel, confidence, source)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (src_company_id, rel, dst_company_id) DO UPDATE
                        SET confidence = EXCLUDED.confidence, source = EXCLUDED.source
                        """,
                        rows,
                    )
                conn.commit()
            return len(rows)

    def _build_industry_competitors(self, top_k: int = 3) -> int:
        with self._db.connection() as conn:
            equities = conn.execute(
                """
                SELECT id, industry, COALESCE(adv_usd_20d, 0) AS adv
                FROM companies
                WHERE is_active AND NOT is_etf
                  AND industry IS NOT NULL AND trim(industry) <> ''
                  AND lower(industry) NOT IN ('unknown', 'etf', 'n/a')
                ORDER BY industry, adv DESC
                """
            ).fetchall()

            by_ind: dict[str, list[int]] = {}
            for r in equities:
                by_ind.setdefault(r["industry"].strip().lower(), []).append(r["id"])

            rows: list[tuple[Any, ...]] = []
            for ids in by_ind.values():
                if len(ids) < 2:
                    continue
                leaders = ids[: top_k + 1]
                for src in ids:
                    added = 0
                    for dst in leaders:
                        if dst == src:
                            continue
                        rows.append((src, dst, "competitor", 0.820, "same_industry_top_adv"))
                        added += 1
                        if added >= top_k:
                            break

            if rows:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO company_relations (src_company_id, dst_company_id, rel, confidence, source)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (src_company_id, rel, dst_company_id) DO UPDATE
                        SET confidence = EXCLUDED.confidence, source = EXCLUDED.source
                        """,
                        rows,
                    )
                conn.commit()
            return len(rows)

    def _build_correlation_peers(self, min_corr: float = 0.45, top_k: int = 5) -> int:
        import pandas as pd

        with self._db.connection() as conn:
            non_etf_ids = {
                r["id"]
                for r in conn.execute("SELECT id FROM companies WHERE is_active AND NOT is_etf").fetchall()
            }
            if len(non_etf_ids) < 2:
                return 0

            bar_rows = conn.execute(
                """
                SELECT company_id, ts::date AS d, close::float8 AS close
                FROM market_bars_1m
                WHERE ts >= now() - INTERVAL '5 years'
                ORDER BY ts ASC
                """
            ).fetchall()

        if not bar_rows:
            return 0

        df = pd.DataFrame(bar_rows)
        df = df[df["company_id"].isin(non_etf_ids)]
        if df.empty:
            return 0

        piv = df.pivot_table(index="d", columns="company_id", values="close", aggfunc="last").sort_index()
        rets = piv.pct_change(fill_method=None)
        # Require at least ~60 overlapping trading days (ideally 250+ with 5Y data)
        min_periods = min(120, max(30, len(rets) // 3))
        corr = rets.corr(min_periods=min_periods)

        edge_rows: list[tuple[Any, ...]] = []
        for cid in corr.columns:
            series = corr[cid].drop(labels=[cid], errors="ignore").dropna()
            series = series[series >= min_corr].sort_values(ascending=False).head(top_k)
            for peer_id, val in series.items():
                conf = round(min(0.999, max(0.001, float(val))), 3)
                edge_rows.append((int(cid), int(peer_id), "peer", conf, "corr_5y_returns"))

        if edge_rows:
            with self._db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO company_relations (src_company_id, dst_company_id, rel, confidence, source)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (src_company_id, rel, dst_company_id) DO UPDATE
                        SET confidence = EXCLUDED.confidence, source = EXCLUDED.source
                        """,
                        edge_rows,
                    )
                conn.commit()
        return len(edge_rows)

    def _build_shared_13f_crowding(self, min_shared_funds: int = 3, top_k: int = 5) -> int:
        """Links equities co-owned by >= min_shared_funds elite 13F funds (exposes hedge-fund crowding/contagion)."""
        with self._db.connection() as conn:
            pairs = conn.execute(
                """
                WITH latest_q AS (
                    SELECT fund_cik, MAX(report_date) AS max_dt
                    FROM institutional_holdings_13f
                    GROUP BY fund_cik
                ),
                stakes AS (
                    SELECT DISTINCT h.fund_cik, h.company_id
                    FROM institutional_holdings_13f h
                    JOIN latest_q lq ON lq.fund_cik = h.fund_cik AND lq.max_dt = h.report_date
                    JOIN companies c ON c.id = h.company_id AND c.is_active AND NOT c.is_etf
                    WHERE h.company_id IS NOT NULL
                      AND COALESCE(h.put_call, '') = ''
                      AND h.value_usd >= 5000000
                ),
                coowned AS (
                    SELECT a.company_id AS src_id, b.company_id AS dst_id, COUNT(*) AS shared_funds
                    FROM stakes a
                    JOIN stakes b ON a.fund_cik = b.fund_cik AND a.company_id <> b.company_id
                    GROUP BY a.company_id, b.company_id
                    HAVING COUNT(*) >= %s
                ),
                ranked AS (
                    SELECT src_id, dst_id, shared_funds,
                           ROW_NUMBER() OVER (PARTITION BY src_id ORDER BY shared_funds DESC, dst_id ASC) AS rn
                    FROM coowned
                )
                SELECT src_id, dst_id, shared_funds
                FROM ranked
                WHERE rn <= %s
                """,
                (int(min_shared_funds), int(top_k)),
            ).fetchall()

            if not pairs:
                return 0
            rows = [
                (
                    int(p["src_id"]),
                    int(p["dst_id"]),
                    "shared_13f_crowding",
                    round(min(0.990, 0.50 + 0.05 * int(p["shared_funds"])), 3),
                    f"elite_13f_shared_{int(p['shared_funds'])}_funds",
                )
                for p in pairs
            ]
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO company_relations (src_company_id, dst_company_id, rel, confidence, source)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (src_company_id, rel, dst_company_id) DO UPDATE
                    SET confidence = EXCLUDED.confidence, source = EXCLUDED.source
                    """,
                    rows,
                )
            conn.commit()
            return len(rows)
