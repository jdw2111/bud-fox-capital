"""Smart Money & Full-Text SEC Filing Scanner Queries ($0 LLM, <50ms Postgres).

Unlocks Bud Fox Capital's 502 MB+ SEC Warehouse directly from the Web Terminal:
  1. `search_sec_filings`   — GIN full-text search across 2,500+ 10-K/10-Q/8-K filings with snippets
  2. `scan_insider_buys`    — Form 4 open-market buy/sell & multi-insider cluster buy scanner
  3. `scan_elite_13f_flows` — Elite biotech & institutional 13F-HR positions + multi-fund clusters
"""

from __future__ import annotations

from typing import Any

from bfc.db import Database


def search_sec_filings(
    admin_db: Database,
    *,
    q: str = "",
    form_type: str | None = None,
    sector: str | None = None,
    limit: int = 40,
) -> dict[str, Any]:
    """Full-text searches `sec_filings.search_tsv` and returns highlighted excerpts."""
    query_str = (q or "").strip()
    clauses = ["c.is_active = true"]
    params: list[Any] = []

    if form_type and form_type.upper() in ("10-K", "10-Q", "8-K"):
        clauses.append("sf.form_type = %s")
        params.append(form_type.upper())
    if sector and sector.strip():
        clauses.append("c.sector = %s")
        params.append(sector.strip())

    with admin_db.connection() as conn:
        if query_str:
            clauses.append("sf.search_tsv @@ websearch_to_tsquery('english', %s)")
            sql = f"""
                WITH q AS (SELECT websearch_to_tsquery('english', %s) AS tsq)
                SELECT sf.id, c.ticker, c.name AS company_name, c.sector,
                       sf.form_type, sf.filing_date, sf.report_date, sf.accession_number,
                       sf.char_count, sf.sha256,
                       ROUND(ts_rank_cd(sf.search_tsv, q.tsq)::NUMERIC, 4)::float8 AS rank,
                       ts_headline(
                           'english',
                           left(sf.full_text, 250000),
                           q.tsq,
                           'StartSel=[[H]], StopSel=[[/H]], MaxWords=34, MinWords=14, MaxFragments=2, FragmentDelimiter= ... '
                       ) AS snippet
                FROM sec_filings sf
                JOIN companies c ON c.id = sf.company_id
                CROSS JOIN q
                WHERE {' AND '.join(clauses)}
                ORDER BY rank DESC, sf.filing_date DESC
                LIMIT %s
            """
            full_params = [query_str, *params, query_str, limit]
            rows = conn.execute(sql, full_params).fetchall()
        else:
            sql = f"""
                SELECT sf.id, c.ticker, c.name AS company_name, c.sector,
                       sf.form_type, sf.filing_date, sf.report_date, sf.accession_number,
                       sf.char_count, sf.sha256,
                       NULL::float8 AS rank,
                       left(COALESCE(
                           sf.sections->>'headline_items',
                           sf.sections->>'mda',
                           sf.sections->>'risk_factors',
                           sf.full_text
                       ), 260) AS snippet
                FROM sec_filings sf
                JOIN companies c ON c.id = sf.company_id
                WHERE {' AND '.join(clauses)}
                ORDER BY sf.filing_date DESC, sf.id DESC
                LIMIT %s
            """
            rows = conn.execute(sql, [*params, limit]).fetchall()

        totals = conn.execute(
            "SELECT COUNT(*) AS docs, COUNT(DISTINCT company_id) AS companies FROM sec_filings"
        ).fetchone()

    return {
        "query": query_str,
        "corpus_docs": int((totals or {}).get("docs") or 0),
        "corpus_companies": int((totals or {}).get("companies") or 0),
        "results": [dict(r) for r in rows],
    }


def scan_insider_transactions(
    admin_db: Database,
    *,
    tx_code: str = "P",
    discretionary_only: bool = True,
    min_value_usd: float = 0.0,
    sector: str | None = None,
    limit: int = 60,
) -> dict[str, Any]:
    """Scans parsed SEC Form 4 insider buys/sells and surfaces multi-insider clusters."""
    clauses = ["c.is_active = true"]
    params: list[Any] = []

    code = (tx_code or "P").strip().upper()
    if code in ("P", "S", "A", "M"):
        clauses.append("it.tx_code = %s")
        params.append(code)
    if discretionary_only:
        clauses.append("it.is_10b5_1 = false")
    if min_value_usd and min_value_usd > 0:
        clauses.append("COALESCE(it.dollar_value_usd, 0) >= %s")
        params.append(min_value_usd)
    if sector and sector.strip():
        clauses.append("c.sector = %s")
        params.append(sector.strip())

    where_sql = " AND ".join(clauses)
    with admin_db.connection() as conn:
        txs = conn.execute(
            f"""
            WITH grouped AS (
                SELECT MIN(it.id) AS id, c.ticker, c.name AS company_name, c.sector,
                       MAX(it.transaction_date) AS transaction_date,
                       MAX(it.filing_date) AS filing_date,
                       it.insider_name,
                       MAX(it.insider_title) AS insider_title,
                       BOOL_OR(it.is_officer) AS is_officer,
                       BOOL_OR(it.is_director) AS is_director,
                       BOOL_OR(it.is_ten_pct_owner) AS is_ten_pct_owner,
                       it.tx_code,
                       SUM(it.shares)::float8 AS shares,
                       CASE WHEN SUM(it.shares) > 0 THEN ROUND((SUM(it.dollar_value_usd) / SUM(it.shares))::NUMERIC, 2)::float8
                            ELSE AVG(it.price_usd)::float8 END AS price_usd,
                       ROUND(COALESCE(SUM(it.dollar_value_usd), 0)::NUMERIC, 2)::float8 AS dollar_value_usd,
                       BOOL_OR(it.is_10b5_1) AS is_10b5_1,
                       it.accession_number,
                       COUNT(*) AS tranche_count
                FROM insider_transactions it
                JOIN companies c ON c.id = it.company_id
                WHERE {where_sql}
                GROUP BY c.ticker, c.name, c.sector, it.insider_name, it.tx_code, it.accession_number
            )
            SELECT * FROM grouped
            ORDER BY COALESCE(dollar_value_usd, 0) DESC, transaction_date DESC NULLS LAST
            LIMIT %s
            """,
            [*params, limit],
        ).fetchall()

        # Top open-market buy clusters (discretionary purchases grouped by company, respecting min_value_usd)
        cluster_clauses = ["c.is_active = true", "it.tx_code = 'P'", "it.is_10b5_1 = false"]
        cluster_params: list[Any] = []
        if sector and sector.strip():
            cluster_clauses.append("c.sector = %s")
            cluster_params.append(sector.strip())
        having_sql = ""
        if min_value_usd and min_value_usd > 0:
            having_sql = "HAVING COALESCE(SUM(it.dollar_value_usd), 0) >= %s"
            cluster_params.append(min_value_usd)
        clusters = conn.execute(
            f"""
            SELECT c.ticker, c.name AS company_name, c.sector,
                   COUNT(DISTINCT it.insider_name) AS distinct_insiders,
                   COUNT(DISTINCT it.accession_number) AS buy_count,
                   ROUND(COALESCE(SUM(it.dollar_value_usd), 0)::NUMERIC, 0)::float8 AS total_buy_usd,
                   MAX(COALESCE(it.transaction_date, it.filing_date)) AS latest_buy_date
            FROM insider_transactions it
            JOIN companies c ON c.id = it.company_id
            WHERE {' AND '.join(cluster_clauses)}
            GROUP BY c.ticker, c.name, c.sector
            {having_sql}
            ORDER BY distinct_insiders DESC, total_buy_usd DESC
            LIMIT 8
            """,
            cluster_params,
        ).fetchall()

        totals = conn.execute(
            """
            SELECT COUNT(*) AS total_txs,
                   COUNT(*) FILTER (WHERE tx_code = 'P' AND NOT is_10b5_1) AS discretionary_buys,
                   COUNT(DISTINCT company_id) AS companies
            FROM insider_transactions
            """
        ).fetchone()

    return {
        "totals": dict(totals or {}),
        "buy_clusters": [dict(r) for r in clusters],
        "transactions": [dict(r) for r in txs],
    }


_FUND_STYLE_ALIASES: dict[str, str] = {
    "biotech": "biotech_specialist",
    "biotech_specialist": "biotech_specialist",
    "healthcare": "biotech_specialist",
    "value": "value_macro",
    "macro": "value_macro",
    "value_macro": "value_macro",
    "multi_strat": "quant_pod",
    "quant": "quant_pod",
    "quant_pod": "quant_pod",
    "activist": "activist_value",
    "activist_value": "activist_value",
    "tech": "tech_growth",
    "growth": "tech_growth",
    "tech_growth": "tech_growth",
}

_ACTION_ALIASES: dict[str, str] = {
    "NEW": "NEW",
    "ADD": "INCREASED",
    "INCREASED": "INCREASED",
    "TRIM": "TRIMMED",
    "TRIMMED": "TRIMMED",
    "HOLD": "UNCHANGED",
    "UNCHANGED": "UNCHANGED",
}


def scan_elite_13f_flows(
    admin_db: Database,
    *,
    fund_style: str | None = None,
    action: str | None = None,
    fund_cik: str | None = None,
    sector: str | None = None,
    ticker: str | None = None,
    include_funds: bool = True,
    limit: int = 80,
) -> dict[str, Any]:
    """Scans latest quarterly 13F-HR positions of elite funds matched to our universe."""
    clauses = ["h.company_id IS NOT NULL", "c.is_active = true"]
    params: list[Any] = []

    norm_style = _FUND_STYLE_ALIASES.get(fund_style.strip().lower(), fund_style.strip().lower()) if (fund_style and fund_style.strip()) else None
    norm_action = _ACTION_ALIASES.get(action.strip().upper()) if (action and action.strip()) else None
    norm_ticker = ticker.strip().upper() if (ticker and ticker.strip()) else None

    if norm_style:
        clauses.append("h.fund_style = %s")
        params.append(norm_style)
    if norm_action:
        clauses.append("h.position_action = %s")
        params.append(norm_action)
    if fund_cik and fund_cik.strip():
        clauses.append("h.fund_cik = %s")
        params.append(fund_cik.strip())
    if sector and sector.strip():
        clauses.append("c.sector = %s")
        params.append(sector.strip())
    if norm_ticker:
        clauses.append("c.ticker = %s")
        params.append(norm_ticker)

    where_sql = " AND ".join(clauses)
    with admin_db.connection() as conn:
        positions = conn.execute(
            f"""
            WITH latest_per_fund AS (
                SELECT DISTINCT ON (fund_cik, cusip, put_call)
                       fund_cik, fund_name, fund_style, report_date, filing_date,
                       company_id, issuer_name, value_usd, shares, put_call,
                       pct_of_fund::float8 AS pct_of_fund,
                       qoq_shares_pct::float8 AS qoq_shares_pct,
                       position_action
                FROM institutional_holdings_13f
                ORDER BY fund_cik, cusip, put_call, report_date DESC
            )
            SELECT h.*, c.ticker, c.name AS company_name, c.sector
            FROM latest_per_fund h
            JOIN companies c ON c.id = h.company_id
            WHERE {where_sql}
            ORDER BY
                CASE h.position_action WHEN 'NEW' THEN 1 WHEN 'INCREASED' THEN 2 ELSE 3 END,
                h.value_usd DESC
            LIMIT %s
            """,
            [*params, limit],
        ).fetchall()

        # Multi-fund conviction clusters (tickers held by 2+ elite funds simultaneously)
        cluster_clauses = ["h.company_id IS NOT NULL", "c.is_active = true"]
        cluster_params: list[Any] = []
        if norm_style:
            cluster_clauses.append("h.fund_style = %s")
            cluster_params.append(norm_style)
        if sector and sector.strip():
            cluster_clauses.append("c.sector = %s")
            cluster_params.append(sector.strip())
        if norm_ticker:
            cluster_clauses.append("c.ticker = %s")
            cluster_params.append(norm_ticker)

        clusters = conn.execute(
            f"""
            WITH latest_per_fund AS (
                SELECT DISTINCT ON (fund_cik, cusip, put_call)
                       fund_cik, fund_name, fund_style, report_date, company_id,
                       value_usd, position_action
                FROM institutional_holdings_13f
                ORDER BY fund_cik, cusip, put_call, report_date DESC
            )
            SELECT c.ticker, c.name AS company_name, c.sector,
                   COUNT(DISTINCT h.fund_cik) AS fund_count,
                   COUNT(DISTINCT h.fund_cik) FILTER (WHERE h.position_action IN ('NEW','INCREASED')) AS funds_adding,
                   SUM(h.value_usd)::bigint AS combined_value_usd,
                   ARRAY_AGG(DISTINCT h.fund_name ORDER BY h.fund_name) AS fund_names
            FROM latest_per_fund h
            JOIN companies c ON c.id = h.company_id
            WHERE {' AND '.join(cluster_clauses)}
            GROUP BY c.ticker, c.name, c.sector
            HAVING COUNT(DISTINCT h.fund_cik) >= 2
            ORDER BY fund_count DESC, funds_adding DESC, combined_value_usd DESC
            LIMIT 10
            """,
            cluster_params,
        ).fetchall()

        funds = (
            conn.execute(
                """
                SELECT fund_cik, fund_name, fund_style, MAX(report_date) AS latest_report, COUNT(*) AS rows
                FROM institutional_holdings_13f
                GROUP BY fund_cik, fund_name, fund_style
                ORDER BY fund_style, fund_name
                """
            ).fetchall()
            if include_funds
            else []
        )

    out: dict[str, Any] = {
        "style_applied": norm_style,
        "action_applied": norm_action,
        "conviction_clusters": [dict(r) for r in clusters],
        "positions": [dict(p) for p in positions],
    }
    if include_funds:
        out["funds"] = [dict(f) for f in funds]
    return out
