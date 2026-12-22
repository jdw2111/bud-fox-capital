"""Ask Bud — Grounded Institutional Research Copilot powered by Dual-Graph Memory & OpenRouter.

Retrieves live, verified facts directly from Bud Fox Capital's PostgreSQL/TimescaleDB
warehouse (verdicts, Bear Critic, 6Y GAAP financials, Form 4 insiders, 13F, options,
crypto perps/TVL, model portfolios & FRED macro) and synthesizes concise, cited answers.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from bfc.config import Settings
from bfc.db import Database

STOP_WORDS = {
    "A", "I", "AM", "AN", "AS", "AT", "BE", "BY", "DO", "GO", "HE", "IF", "IN", "IS", "IT", "ME",
    "MY", "NO", "OF", "OK", "ON", "OR", "SO", "TO", "UP", "US", "WE", "ALL", "AND", "ANY", "ARE",
    "ASK", "BAD", "BIG", "BUD", "BUY", "CAN", "DAY", "DID", "DOW", "ETF", "FDA", "FOR", "GET",
    "HAS", "HOW", "KEY", "LOW", "MAX", "MIN", "NEW", "NOT", "NOW", "OFF", "OLD", "ONE", "OUR",
    "OUT", "OWN", "PAY", "PER", "PUT", "RUN", "SAY", "SEC", "SEE", "SET", "SPY", "THE", "TOP",
    "TWO", "USE", "WAY", "WHO", "WHY", "WIN", "YES", "YET", "YOU", "BEAR", "BEST", "BULL", "CALL",
    "CASH", "COST", "DATA", "DESK", "FIND", "FLOW", "FUND", "GOOD", "HIGH", "HOLD", "IDEA", "INFO",
    "LONG", "LOOK", "LOSS", "MAKE", "MORE", "MOST", "MOVE", "NAME", "NEWS", "NEXT", "OPEN", "OVER",
    "PAIR", "PEAK", "PICK", "PLAN", "PLAY", "RATE", "RISK", "SELL", "SHOW", "SIDE", "SIZE", "SOME",
    "SPOT", "STOP", "TECH", "TELL", "TEST", "THAT", "THEM", "THIS", "TIME", "VIEW", "WEEK", "WHAT",
    "WHEN", "WITH", "WORK", "YEAR", "YOUR", "ABOUT", "ALERT", "ALPHA", "CHART", "CHECK", "CLOSE",
    "MODEL", "MONEY", "PRICE", "RATIO", "SCORE", "SHORT", "STOCK", "TRADE", "TREND", "VALUE", "VIEWS",
    "WATCH", "WHICH", "WHERE", "WORST", "YIELD", "CRYPTO", "DESKS", "EQUITY", "MARKET", "OPTION",
    "SECTOR", "SIGNAL", "SPREAD", "STOCKS", "VERSUS",
}


def extract_mentioned_tickers(question: str, valid_tickers: set[str]) -> list[str]:
    """Extracts up to 5 valid universe tickers mentioned in a natural-language question."""
    found: list[str] = []
    # 1. Explicit $TICKER tags always match first
    for m in re.findall(r"\$([A-Za-z]{1,6})\b", question):
        sym = m.upper()
        if sym in valid_tickers and sym not in found:
            found.append(sym)
    # 2. Standalone uppercase or known ticker tokens
    for raw in re.findall(r"\b([A-Za-z]{1,6})\b", question):
        sym = raw.upper()
        if sym not in valid_tickers or sym in found:
            continue
        if sym in STOP_WORDS and raw != sym:
            continue
        if len(sym) == 1 and raw != sym:
            continue
        # Only match ambiguous English-word tickers if written in ALL CAPS (e.g. "ALL", "NOW", "LOW", "KEY")
        if sym in STOP_WORDS and raw == sym and len(sym) <= 3:
            continue
        if raw == sym or len(sym) >= 3:
            if sym not in STOP_WORDS:
                found.append(sym)
    return found[:5]


def _gather_grounded_context(db: Database, question: str, user_handle: str) -> tuple[str, list[str]]:
    """Queries live Postgres for ticker dossiers, consensus leaders, insiders, crypto & models."""
    q_low = question.lower()
    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        uid = u["id"] if u else None

        all_tkrs = {
            str(r["ticker"]).upper()
            for r in conn.execute("SELECT ticker FROM companies WHERE is_active = true").fetchall()
        }
        mentioned = extract_mentioned_tickers(question, all_tkrs)

        blocks: list[str] = []
        citations: list[str] = list(mentioned)

        # 1. Deep dossiers for any explicitly mentioned tickers
        for sym in mentioned:
            comp = conn.execute(
                "SELECT id, ticker, name, sector, industry, market_cap_usd FROM companies WHERE ticker = %s",
                (sym,),
            ).fetchone()
            if not comp:
                continue
            cid = int(comp["id"])
            px = conn.execute(
                "SELECT close::float8 AS close FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
                (cid,),
            ).fetchone()
            con = conn.execute(
                """
                SELECT consensus_score::float8 AS score, bullish_desks, bearish_desks, desks_reporting
                FROM v_user_consensus_signals WHERE user_id = %s AND company_id = %s
                """,
                (uid, cid),
            ).fetchone()
            verdicts = conn.execute(
                """
                SELECT dr.name AS desk_name, v.desk_code, v.stance, v.confidence::float8 AS conf,
                       left(v.summary, 180) AS summary, left(v.invalidation_rule, 110) AS inv
                FROM v_latest_fresh_verdicts v
                JOIN desk_registry dr ON dr.code = v.desk_code
                WHERE v.company_id = %s
                ORDER BY (v.desk_code = 'bear_critic') DESC, ABS(v.stance * v.confidence) DESC
                LIMIT 8
                """,
                (cid,),
            ).fetchall()
            ev = conn.execute(
                "SELECT event_type, title, event_date FROM corporate_events WHERE company_id = %s AND event_date >= CURRENT_DATE ORDER BY event_date ASC LIMIT 2",
                (cid,),
            ).fetchall()
            lines = [
                f"TICKER {sym} ({comp['name']} · {comp['sector']}/{comp['industry']}) Spot=${px['close']:.2f}" if px else f"TICKER {sym} ({comp['name']})",
                f"  Consensus: score={con['score']:+.3f} ({con['bullish_desks']}B/{con['bearish_desks']}S of {con['desks_reporting']} desks)" if con else "  Consensus: pending sweep",
            ]
            for v in verdicts:
                lines.append(f"  - [{v['desk_name']} | stance={v['stance']:+d}, conf={v['conf']:.2f}]: {v['summary']}")
            for e in ev:
                lines.append(f"  - Next Catalyst: {e['event_type']} on {e['event_date']} ({e['title']})")
            blocks.append("\n".join(lines))

        # 2. Cross-universe top signals (always helpful for discovery & market context)
        top_bull = conn.execute(
            """
            SELECT s.ticker, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                   s.consensus_score::float8 AS score
            FROM v_user_consensus_signals s
            WHERE s.user_id = %s AND s.consensus_score > 0
            ORDER BY s.consensus_score DESC LIMIT 8
            """,
            (uid,),
        ).fetchall()
        top_bear = conn.execute(
            """
            SELECT s.ticker, s.sector, s.bullish_desks, s.bearish_desks, s.desks_reporting,
                   s.consensus_score::float8 AS score
            FROM v_user_consensus_signals s
            WHERE s.user_id = %s AND s.consensus_score < 0
            ORDER BY s.consensus_score ASC LIMIT 8
            """,
            (uid,),
        ).fetchall()
        blocks.append(
            "TOP BULLISH CONSENSUS:\n"
            + ("\n".join(f"  {r['ticker']} ({r['sector']}): {r['score']:+.3f} ({r['bullish_desks']}B/{r['bearish_desks']}S)" for r in top_bull) or "  None")
        )
        blocks.append(
            "TOP BEARISH CONSENSUS:\n"
            + ("\n".join(f"  {r['ticker']} ({r['sector']}): {r['score']:+.3f} ({r['bullish_desks']}B/{r['bearish_desks']}S)" for r in top_bear) or "  None")
        )
        for r in [*top_bull[:3], *top_bear[:3]]:
            if r["ticker"] not in citations:
                citations.append(r["ticker"])

        # 3. Intent-specific enrichment (Crypto, Insiders, Biotech/Catalysts, Model Portfolios)
        if any(k in q_low for k in ("crypto", "btc", "eth", "sol", "funding", "perp", "tvl", "token")):
            cr = conn.execute(
                """
                SELECT s.ticker, s.bullish_desks, s.bearish_desks, s.desks_reporting, s.consensus_score::float8 AS score
                FROM v_user_consensus_signals s
                JOIN companies c ON c.id = s.company_id
                WHERE s.user_id = %s AND c.sector = 'Crypto'
                ORDER BY ABS(s.consensus_score) DESC LIMIT 10
                """,
                (uid,),
            ).fetchall()
            if cr:
                blocks.append(
                    "CRYPTO CONSENSUS LEADERS:\n"
                    + "\n".join(f"  {r['ticker']}: {r['score']:+.3f} ({r['bullish_desks']}B/{r['bearish_desks']}S of {r['desks_reporting']})" for r in cr)
                )

        if any(k in q_low for k in ("insider", "form 4", "buying", "ceo", "cfo", "13f", "smart money")):
            ins = conn.execute(
                """
                SELECT c.ticker, it.insider_name, it.insider_title, it.dollar_value_usd::float8 AS val, it.transaction_date
                FROM insider_transactions it JOIN companies c ON c.id = it.company_id
                WHERE it.tx_code = 'P' AND NOT it.is_10b5_1
                ORDER BY it.transaction_date DESC, it.dollar_value_usd DESC LIMIT 10
                """
            ).fetchall()
            if ins:
                blocks.append(
                    "RECENT FORM 4 DISCRETIONARY INSIDER BUYS:\n"
                    + "\n".join(f"  {r['ticker']}: {r['insider_name']} ({r['insider_title']}) bought ${r['val']:,.0f} on {r['transaction_date']}" for r in ins)
                )

        if any(k in q_low for k in ("biotech", "fda", "trial", "clinical", "earning", "catalyst")):
            cats = conn.execute(
                """
                SELECT c.ticker, ce.event_type, ce.title, ce.event_date
                FROM corporate_events ce JOIN companies c ON c.id = ce.company_id
                WHERE ce.event_date BETWEEN CURRENT_DATE AND CURRENT_DATE + 30
                ORDER BY ce.event_date ASC LIMIT 12
                """
            ).fetchall()
            if cats:
                blocks.append(
                    "UPCOMING 30D CATALYSTS:\n"
                    + "\n".join(f"  {r['event_date']} {r['ticker']} [{r['event_type']}]: {r['title'][:90]}" for r in cats)
                )

        if any(k in q_low for k in ("portfolio", "model", "alpaca", "position", "pnl", "book", "trade")):
            mps = conn.execute(
                """
                SELECT mp.name, mp.code, COUNT(p.id) FILTER (WHERE p.status='open') AS open_cnt,
                       COALESCE(SUM(p.unrealized_usd) FILTER (WHERE p.status='open'), 0)::float8 AS upnl
                FROM model_portfolios mp
                LEFT JOIN model_portfolio_positions p ON p.portfolio_id = mp.id
                GROUP BY mp.id ORDER BY mp.id
                """
            ).fetchall()
            if mps:
                blocks.append(
                    "ACTIVE MODEL PORTFOLIOS:\n"
                    + "\n".join(f"  {r['name']} ({r['code']}): {r['open_cnt']} open, unrealized ${r['upnl']:+,.2f}" for r in mps)
                )

    return "\n\n".join(blocks), citations[:8]


def ask_bud_copilot(
    db: Database,
    settings: Settings,
    *,
    user_handle: str,
    question: str,
) -> dict[str, Any]:
    """Answers an investor question grounded strictly in Bud Fox Capital's live database."""
    q = question.strip()
    if not q:
        raise ValueError("Question cannot be empty.")

    context_blob, citations = _gather_grounded_context(db, q, user_handle)

    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        uid = u["id"] if u else None

    system_prompt = (
        "You are Bud, the senior CIO Research Copilot for Bud Fox Capital. "
        "STRICT GROUNDING RULES:\n"
        "1. Answer concisely (3-8 bullet points or short paragraphs) using ONLY verified facts from the provided "
        "BUD FOX LIVE DATABASE CONTEXT below. NEVER invent prices, multiples, or desk calls.\n"
        "2. Highlight key convictions, Bear Critic risks, and actionable trade framing.\n"
        "3. If a requested ticker hasn't been swept yet or data is missing, state that transparently.\n"
        "4. Format ticker symbols cleanly in UPPERCASE."
    )

    model_used = settings.openrouter_fast_model or "deepseek/deepseek-v4.1-flash-1214"
    tokens_used = 0
    answer_text = ""

    if settings.openrouter_api_key:
        try:
            with httpx.Client(timeout=35.0) as client:
                r = client.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.openrouter_api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://bfcap.ai",
                        "X-Title": "Bud Fox Capital Ask Bud Copilot",
                    },
                    json={
                        "model": model_used,
                        "temperature": 0.2,
                        "max_tokens": 900,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {
                                "role": "user",
                                "content": f"BUD FOX LIVE DATABASE CONTEXT:\n<<<DATA\n{context_blob[:12000]}\nDATA>>>\n\nOPERATOR QUESTION:\n{q}",
                            },
                        ],
                    },
                )
                r.raise_for_status()
                body = r.json()
                answer_text = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
                usage = body.get("usage") or {}
                tokens_used = int(usage.get("total_tokens") or 0)
        except Exception as exc:  # noqa: BLE001
            answer_text = f"Live LLM synthesis temporarily unavailable ({exc}). Here is the raw verified context from your terminal:\n\n{context_blob[:1500]}"
            model_used = "sql_fallback"
    else:
        answer_text = f"OpenRouter not configured; returning grounded SQL snapshot:\n\n{context_blob[:1500]}"
        model_used = "sql_fallback"

    if uid:
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO copilot_messages (user_id, role, content, citations_json) VALUES (%s, 'user', %s, %s::jsonb)",
                (uid, q, json.dumps(citations)),
            )
            conn.execute(
                """
                INSERT INTO copilot_messages (user_id, role, content, citations_json, model_used, tokens_used)
                VALUES (%s, 'assistant', %s, %s::jsonb, %s, %s)
                """,
                (uid, answer_text, json.dumps(citations), model_used, tokens_used),
            )
            conn.commit()

    return {
        "question": q,
        "answer": answer_text,
        "citations": citations,
        "model_used": model_used,
        "tokens_used": tokens_used,
    }


def list_copilot_history(db: Database, *, user_handle: str = "bud", limit: int = 20) -> list[dict[str, Any]]:
    with db.connection() as conn:
        u = conn.execute("SELECT id FROM users WHERE handle = %s", (user_handle,)).fetchone()
        if not u:
            return []
        rows = conn.execute(
            """
            SELECT id, role, content, citations_json AS citations, model_used, tokens_used, created_at
            FROM copilot_messages
            WHERE user_id = %s
            ORDER BY id DESC
            LIMIT %s
            """,
            (u["id"], limit),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]
