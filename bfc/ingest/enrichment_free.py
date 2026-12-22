"""FREE Multi-Desk Enrichment Ingestor (Yahoo Finance Info, Short Interest, Earnings, News).

Lights up the `short_interest`, `earnings_guidance`, `fundamentals`, and `sentiment_news`
desks across all 695 companies at $0 API cost by capturing:
  - Short % of float, days-to-cover (short ratio), institutional & insider ownership
  - Valuation & growth ratios (forward P/E, PEG, rev/earnings growth, margins, FCF)
  - Consensus analyst target prices, ratings & analyst count
  - Next earnings date -> upserted as a binary `corporate_events` catalyst
  - Latest 8 news headlines & publishers -> immutable `evidence_snapshots` receipt
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timezone
from typing import Any

from bfc.db import Database

log = logging.getLogger("bfc.ingest.enrichment")


def _extract_next_earnings_date(cal: Any) -> date | None:
    if not cal:
        return None
    raw = None
    if isinstance(cal, dict):
        raw = cal.get("Earnings Date") or cal.get("earningsDate")
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def _extract_news_items(raw_news: Any, limit: int = 8) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    if not isinstance(raw_news, list):
        return out
    for item in raw_news[:limit]:
        if not isinstance(item, dict):
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else item
        title = str(content.get("title") or item.get("title") or "").strip()
        if not title:
            continue
        pub_obj = content.get("provider") if isinstance(content.get("provider"), dict) else {}
        publisher = str(pub_obj.get("displayName") or item.get("publisher") or "").strip()
        pub_date = str(content.get("pubDate") or item.get("providerPublishTime") or "").strip()
        out.append({"title": title[:220], "publisher": publisher[:60], "published": pub_date[:30]})
    return out


class FreeEnrichmentIngestor:
    """Zero-cost short interest, analyst estimates, earnings calendar & news ingestor."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def enrich_companies(self, limit: int = 100, prioritize_explorations: bool = True) -> dict[str, int]:
        """Fetches short interest, fundamentals, earnings date, and recent headlines."""
        import yfinance as yf

        order_clause = (
            """
            ORDER BY
                (EXISTS (SELECT 1 FROM explorations e WHERE e.company_id = c.id)) DESC,
                (en.last_enrich IS NULL) DESC,
                COALESCE(c.adv_usd_20d, 0) DESC,
                c.id ASC
            """
            if prioritize_explorations
            else """
            ORDER BY
                (en.last_enrich IS NULL) DESC,
                en.last_enrich ASC NULLS FIRST,
                COALESCE(c.adv_usd_20d, 0) DESC
            """
        )

        with self._db.connection() as conn:
            targets = conn.execute(
                f"""
                SELECT c.id, c.ticker
                FROM companies c
                LEFT JOIN LATERAL (
                    SELECT max(as_of_ts) AS last_enrich
                    FROM evidence_snapshots es
                    WHERE es.company_id = c.id
                      AND es.source_vendor = 'yahoo_free'
                      AND es.snapshot_kind = 'fundamentals_short_news'
                ) en ON true
                WHERE c.is_active AND NOT c.is_etf AND COALESCE(c.sector, '') <> 'Crypto'
                {order_clause}
                LIMIT %s
                """,
                (limit,),
            ).fetchall()

        ok, err, earnings_added, news_total = 0, 0, 0, 0
        for idx, row in enumerate(targets, 1):
            cid = row["id"]
            sym = row["ticker"]
            try:
                tk = yf.Ticker(sym)
                info = tk.info or {}
                cal = None
                try:
                    cal = tk.calendar
                except Exception:
                    cal = None
                raw_news = None
                try:
                    raw_news = tk.news
                except Exception:
                    raw_news = None

                next_earnings = _extract_next_earnings_date(cal)
                news_items = _extract_news_items(raw_news, limit=8)
                news_total += len(news_items)

                mkt_cap = info.get("marketCap")
                payload: dict[str, Any] = {
                    "ticker": sym,
                    "as_of_utc": datetime.now(timezone.utc).isoformat(),
                    "short_interest": {
                        "short_pct_of_float": info.get("shortPercentOfFloat"),
                        "short_ratio_days_to_cover": info.get("shortRatio"),
                        "shares_short": info.get("sharesShort"),
                        "shares_short_prior_month": info.get("sharesShortPriorMonth"),
                        "float_shares": info.get("floatShares"),
                        "held_pct_institutions": info.get("heldPercentInstitutions"),
                        "held_pct_insiders": info.get("heldPercentInsiders"),
                    },
                    "fundamentals_and_estimates": {
                        "market_cap_usd": mkt_cap,
                        "enterprise_value": info.get("enterpriseValue"),
                        "trailing_pe": info.get("trailingPE"),
                        "forward_pe": info.get("forwardPE"),
                        "peg_ratio": info.get("pegRatio"),
                        "price_to_sales": info.get("priceToSalesTrailing12Months"),
                        "ev_to_ebitda": info.get("enterpriseToEbitda"),
                        "revenue_growth": info.get("revenueGrowth"),
                        "earnings_growth": info.get("earningsGrowth"),
                        "gross_margins": info.get("grossMargins"),
                        "operating_margins": info.get("operatingMargins"),
                        "profit_margins": info.get("profitMargins"),
                        "free_cashflow": info.get("freeCashflow"),
                        "beta": info.get("beta"),
                        "target_mean_price": info.get("targetMeanPrice"),
                        "target_high_price": info.get("targetHighPrice"),
                        "target_low_price": info.get("targetLowPrice"),
                        "recommendation_key": info.get("recommendationKey"),
                        "recommendation_mean": info.get("recommendationMean"),
                        "analyst_count": info.get("numberOfAnalystOpinions"),
                        "next_earnings_date": next_earnings.isoformat() if next_earnings else None,
                    },
                    "recent_news": news_items,
                }

                with self._db.connection() as conn:
                    if isinstance(mkt_cap, (int, float)) and mkt_cap > 0:
                        conn.execute(
                            "UPDATE companies SET market_cap_usd = %s WHERE id = %s",
                            (int(mkt_cap), cid),
                        )
                    if next_earnings:
                        ext_id = f"yf_earn_{sym}_{next_earnings.isoformat()}"
                        conn.execute(
                            """
                            INSERT INTO corporate_events
                                (company_id, event_type, title, event_date, is_binary, external_id, payload)
                            VALUES (%s, 'earnings', %s, %s, true, %s, %s::jsonb)
                            ON CONFLICT (company_id, event_type, external_id) DO NOTHING
                            """,
                            (
                                cid,
                                f"{sym} Scheduled Quarterly Earnings Release",
                                next_earnings,
                                ext_id,
                                '{"source":"yahoo_free"}',
                            ),
                        )
                        earnings_added += 1
                    conn.commit()

                self._db.save_evidence_snapshot(
                    company_id=cid,
                    source_vendor="yahoo_free",
                    snapshot_kind="fundamentals_short_news",
                    payload=payload,
                )
                ok += 1
                if idx % 25 == 0 or idx == len(targets):
                    log.info("Enrichment progress: %d/%d (ok=%d, err=%d)", idx, len(targets), ok, err)
                time.sleep(0.25)
            except Exception as exc:  # noqa: BLE001
                err += 1
                log.warning("Enrichment skip %s: %s", sym, exc)
                continue

        return {"tickers_ok": ok, "errors": err, "earnings_events": earnings_added, "headlines": news_total}
