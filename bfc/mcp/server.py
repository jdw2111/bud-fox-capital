"""Strict Read-Only MCP Stdio Server for Bud Fox Capital (Zero HTTP Exposure).

Security architecture:
  - Transport: Pure JSON-RPC 2.0 over stdin/stdout (intended for Ed25519 SSH tunneling:
    `ssh budfox docker exec -i bfc-engine bfc mcp-stdio --handle bud`).
  - Zero public HTTP surface, zero IP allowlists needed, zero extra dependencies.
  - Physically read-only: NO order execution, NO trade approval mutations, NO settings
    writes, NO arbitrary SQL, NO raw env/secret exposure.
  - Every `tools/call` is recorded in `mcp_audit_log` with latency, status & sanitized args.
"""

from __future__ import annotations

import json
import re
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, TextIO
from uuid import UUID

from bfc.config import Settings
from bfc.db import Database
from bfc.ops.analytics import compare_tickers, compute_portfolio_attribution
from bfc.ops.model_portfolios import fetch_model_portfolios_overview
from bfc.ops.performance import fetch_desks_market_views
from bfc.ops.risk import compute_model_portfolio_risk, list_upcoming_catalysts
from bfc.ops.scanner import scan_elite_13f_flows, scan_insider_transactions, search_sec_filings
from bfc.ops.tradelab import fetch_trade_lab_chain
from bfc.ops.watchlists_alerts import build_morning_briefing, list_user_watchlists

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "bud-fox-capital-readonly", "version": "1.1.0"}
MAX_TEXT_CHARS = 24_000
COMPACT_THRESHOLD_CHARS = 14_000

_SAFE_HARBOR_RE = re.compile(
    r"(?:forward[- ]looking statements|safe harbor|non-gaap financial measures|conference call is being recorded)",
    re.IGNORECASE,
)
_QA_SPLIT_RE = re.compile(
    r"(?:\bquestion[- ]and[- ]answer\b|\bq&a session\b|our first question comes from|we will now open the (?:call|line) for questions)",
    re.IGNORECASE,
)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, UUID):
        return str(obj)
    return str(obj)


def _safe_dumps(data: Any) -> str:
    """Serializes tool output as guaranteed valid JSON (compact when large, never chops mid-JSON)."""
    pretty = json.dumps(data, default=_json_default, indent=2)
    if len(pretty) <= COMPACT_THRESHOLD_CHARS:
        return pretty
    compact = json.dumps(data, default=_json_default, separators=(",", ":"))
    if len(compact) <= MAX_TEXT_CHARS:
        return compact
    # Structurally trim largest list field so output remains 100% valid JSON
    if isinstance(data, dict):
        trimmed = dict(data)
        list_keys = sorted(
            [k for k, v in trimmed.items() if isinstance(v, list) and len(v) > 3],
            key=lambda k: len(json.dumps(trimmed[k], default=_json_default, separators=(",", ":"))),
            reverse=True,
        )
        for k in list_keys:
            orig_len = len(trimmed[k])
            while len(trimmed[k]) > 3:
                trimmed[k] = trimmed[k][: max(3, int(len(trimmed[k]) * 0.7))]
                trimmed["_truncated_notice"] = f"Trimmed '{k}' from {orig_len} to {len(trimmed[k])} items to stay within context budget."
                cand = json.dumps(trimmed, default=_json_default, separators=(",", ":"))
                if len(cand) <= MAX_TEXT_CHARS:
                    return cand
    elif isinstance(data, list) and len(data) > 3:
        arr = list(data)
        orig_len = len(arr)
        while len(arr) > 3:
            arr = arr[: max(3, int(len(arr) * 0.7))]
            cand = json.dumps(
                {"items": arr, "total_before_trim": orig_len, "trimmed": True},
                default=_json_default,
                separators=(",", ":"),
            )
            if len(cand) <= MAX_TEXT_CHARS:
                return cand
    return json.dumps(
        {"truncated": True, "preview": compact[: MAX_TEXT_CHARS - 200]},
        default=_json_default,
        separators=(",", ":"),
    )


def _center_strikes_around_spot(
    contracts: list[dict[str, Any]],
    spot: float | None,
    half_window: int = 8,
) -> list[dict[str, Any]]:
    """Selects up to `2 * half_window` contracts centered symmetrically around `spot`."""
    if not contracts:
        return []
    ordered = sorted(contracts, key=lambda c: float(c.get("strike") or 0.0))
    if not spot or len(ordered) <= half_window * 2:
        return ordered
    atm_idx = min(range(len(ordered)), key=lambda i: abs(float(ordered[i].get("strike") or 0.0) - spot))
    lo = max(0, atm_idx - half_window)
    hi = min(len(ordered), lo + half_window * 2)
    lo = max(0, hi - half_window * 2)
    return ordered[lo:hi]


def _extract_transcript_excerpt(
    text: str,
    *,
    section: str = "prepared",
    max_chars: int = 2400,
) -> str:
    """Strips operator greetings & safe-harbor boilerplate so excerpts start at real management commentary."""
    raw = (text or "").strip()
    if not raw:
        return ""
    if section == "raw":
        return raw[:max_chars]
    if section == "qa":
        m = _QA_SPLIT_RE.search(raw)
        if m:
            return raw[m.start() : m.start() + max_chars].strip()
        return raw[len(raw) // 2 : len(raw) // 2 + max_chars].strip()

    # Prepared remarks: skip leading operator / safe-harbor paragraphs
    paras = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
    if len(paras) <= 1:
        # Fallback: skip past last safe-harbor sentence in the opening 2,500 chars
        head = raw[:2500]
        matches = list(_SAFE_HARBOR_RE.finditer(head))
        if matches:
            pos = matches[-1].end()
            nxt_period = raw.find(".", pos)
            start = (nxt_period + 1) if nxt_period != -1 and nxt_period < pos + 400 else pos
            cleaned = raw[start:].strip()
            if len(cleaned) >= 200:
                return cleaned[:max_chars]
        return raw[:max_chars]

    start_idx = 0
    for idx, p in enumerate(paras[:8]):
        low = p.lower()
        if (
            _SAFE_HARBOR_RE.search(p)
            or low.startswith("operator")
            or "good afternoon" in low
            or "good morning" in low
            or "investor relations" in low
        ):
            start_idx = idx + 1
    body = "\n\n".join(paras[start_idx:]) if start_idx < len(paras) else raw
    return body[:max_chars].strip()


READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_morning_briefing",
        "description": "60-second executive tear sheet: FRED macro/VIX/credit regime, top bullish & bearish consensus calls with Lead + Skeptic summaries, deduplicated 7D catalysts, compact watchlist summaries, and unread alerts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_watchlists": {
                    "type": "boolean",
                    "default": False,
                    "description": "If false (default), returns compact watchlist counts & top movers to keep output lean; set true for every watchlist row.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_consensus_signals",
        "description": "Returns ranked multi-desk consensus signals personalized to the user's profile. Defaults to min_desks=3 so 1-desk noise doesn't bury real multi-desk alignment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "direction": {"type": "string", "enum": ["all", "bullish", "bearish"], "default": "all"},
                "sector": {"type": "string", "description": "Optional exact sector name (e.g. Information Technology, Healthcare, Crypto)."},
                "min_abs_score": {"type": "number", "default": 0.0, "minimum": 0.0, "maximum": 1.0},
                "min_desks": {"type": "integer", "default": 3, "minimum": 1, "maximum": 14},
                "only_qualifying": {"type": "boolean", "default": False, "description": "If true, returns only signals that pass all structuring/liquidity gates."},
                "sort_by": {"type": "string", "enum": ["abs_score", "conviction", "desks"], "default": "abs_score"},
                "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_stock_dossier",
        "description": "Full read-only dossier for any equity, ADR, ETF, or Crypto ticker: spot price, consensus score (with universe fallback if outside user packs), Gemini 4 Carbon Bear Critic counter-case, all specialist desk verdicts, valuation/tokenomics & FMP street targets, upcoming catalysts, recent Form 4 insiders, and top Elite 13F holders.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Ticker symbol (e.g. NVDA, TSM, LLY, VRTX, BTC, SOL)."},
            },
            "required": ["ticker"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "compare_tickers",
        "description": "Side-by-side comparison of 2 to 4 tickers across returns, pairwise return correlation matrix, equity valuation / crypto tokenomics, and specialist desk divergences.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tickers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 4,
                    "description": "List of 2-4 ticker symbols (e.g. ['NVDA','AMD','TSM']).",
                },
                "days": {"type": "integer", "default": 180, "minimum": 30, "maximum": 1095},
            },
            "required": ["tickers"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_desk_market_views",
        "description": "Concise current market stance (-100..+100), bull/bear split, strongest/weakest sectors, and rationales across all 14 active specialist desks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_examples": {
                    "type": "boolean",
                    "default": False,
                    "description": "If false (default), omits top_bulls/top_bears/takeaways arrays so all 14 desks fit cleanly inline.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_upcoming_catalysts",
        "description": "Deduplicated forward catalyst calendar (Earnings, ClinicalTrials Phase 2/3 readouts, SEC S-3 shelves) cross-linked to live consensus scores and open model positions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 180},
                "event_type": {"type": "string", "enum": ["all", "earnings", "clinical_readout", "s3_shelf"], "default": "all"},
                "sector": {"type": "string", "default": "all"},
                "only_held": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 35, "minimum": 1, "maximum": 120},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "search_sec_filings",
        "description": "Unified search across downloaded SEC 10-K, 10-Q, and 8-K filings (and optionally earnings transcripts via doc_types). Returns deduplicated matches with clean excerpts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or phrase to search in filings (e.g. 'blackwell', 'going concern', 'FDA', 'share repurchase')."},
                "ticker": {"type": "string", "description": "Optional ticker filter (e.g. NVDA, LLY)."},
                "form": {"type": "string", "description": "Optional single form filter: 10-K, 10-Q, or 8-K."},
                "doc_types": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["10-K", "10-Q", "8-K", "transcript", "all"]},
                    "description": "Document types to search. Defaults to ['10-K','10-Q','8-K'] (strictly SEC filings). Pass ['transcript'] or ['all'] to include earnings transcripts.",
                },
                "sector": {"type": "string"},
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 40},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "scan_insider_buys",
        "description": "Scans recent SEC Form 4 discretionary open-market insider buys (excluding 10b5-1 scheduled plans), aggregated by filing accession with consistent min_value_usd cluster filtering.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_value_usd": {"type": "number", "default": 100000.0, "minimum": 0.0},
                "sector": {"type": "string"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "scan_elite_13f",
        "description": "Queries quarterly SEC 13F-HR holdings and position changes of elite biotech & institutional hedge funds (Baker Bros, RA Capital, Perceptive, Berkshire, Appaloosa, etc.). Supports single-ticker lookup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Optional single ticker to inspect all elite 13F holders for that stock."},
                "style": {
                    "type": "string",
                    "description": "Optional style filter: biotech_specialist (alias: biotech), activist_value, quant_pod (alias: multi_strat), tech_growth, value_macro (alias: value).",
                },
                "action": {"type": "string", "description": "Optional action filter: NEW, INCREASED (alias: ADD), TRIMMED (alias: TRIM), UNCHANGED (alias: HOLD)."},
                "sector": {"type": "string"},
                "include_funds": {"type": "boolean", "default": False, "description": "If true, includes the full 45-fund directory."},
                "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 60},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_options_chain",
        "description": "Returns live multi-expiry options chains centered symmetrically around spot_px with ATM straddle implied move %, OPRA Greeks (delta/theta), bid/ask/mid, IV, and OI.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Optionable ticker symbol (e.g. NVDA, TSM, AAPL, LLY)."},
                "expiry": {"type": "string", "description": "Optional exact expiry date filter (YYYY-MM-DD)."},
                "min_dte": {"type": "integer", "minimum": 0, "maximum": 365},
                "max_dte": {"type": "integer", "minimum": 1, "maximum": 730},
                "strikes_around_atm": {"type": "integer", "default": 6, "minimum": 2, "maximum": 15, "description": "Number of strikes above and below spot per side (default 6 -> up to 12 centered calls + 12 centered puts per expiry)."},
            },
            "required": ["ticker"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_earnings_transcripts",
        "description": "Returns historical earnings call transcripts, management tone score (-100 to +100), guidance-raise flags, key quotes, and boilerplate-stripped Prepared Remarks or Q&A excerpts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Equity ticker symbol (e.g. NVDA, AAPL, LLY)."},
                "limit": {"type": "integer", "default": 4, "minimum": 1, "maximum": 12},
                "section": {"type": "string", "enum": ["prepared", "qa", "raw"], "default": "prepared", "description": "Excerpt focus: 'prepared' strips operator/safe-harbor boilerplate; 'qa' jumps to analyst Q&A; 'raw' starts at char 0."},
                "include_full_text": {"type": "boolean", "default": False, "description": "If true, returns up to 10,000 chars of the most recent transcript."},
            },
            "required": ["ticker"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "find_regime_analogs",
        "description": "Finds historical 15-year chart pattern analogs for a ticker conditioned on 20-year macro/credit regimes (HY OAS, yield curve, VIX, Fed Funds) and S&P 500 valuation stretch, comparing Raw Chart vs. Apples-to-Apples forward returns.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Ticker symbol (e.g. NVDA, SPY, AAPL, LLY)."},
                "window_days": {"type": "integer", "default": 60, "minimum": 15, "maximum": 120},
                "top_k": {"type": "integer", "default": 10, "minimum": 3, "maximum": 20},
            },
            "required": ["ticker"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "run_thematic_basket_lab",
        "description": "Runs Goldman-style Thematic Basket backtests across 6 illustrative desk-weight strategy proxies (Equal-Weight, Balanced Multi-Desk, Momentum/Tech-Only, Fundamental Quality-Only, Macro-Regime Adaptive, Concentrated Top-5) over 1-10 years using current constituents (exploratory). Pass basket_code='leaderboard' for all 8 themes head-to-head, or a specific theme code (ai_infra, power_defense, biotech_glp1, quality_compounders, financials_credit, cloud_cyber, consumer_experiences, crypto_digital).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "basket_code": {"type": "string", "default": "leaderboard"},
                "years": {"type": "integer", "default": 5, "minimum": 1, "maximum": 10},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_model_portfolios",
        "description": "Returns read-only performance, live open positions (with entry, mark, stops, unrealized P&L & legs), risk/beta/correlation guardrails, and P&L attribution across automated paper Model Portfolios.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "portfolio_code": {"type": "string", "description": "Optional single model code (e.g. big3_options_050, sniper_062, biotech_alpha_045, crypto_flow_055, baseline_momentum)."},
                "include_positions": {"type": "boolean", "default": True, "description": "If true, includes live open positions for the requested portfolio (or top open positions across portfolios)."},
                "include_attribution": {"type": "boolean", "default": False, "description": "Set true to include full sector/desk attribution breakdown."},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_watchlists",
        "description": "Returns the user's saved Watchlists with live spot prices, 5D/20D returns, consensus scores, and next catalysts.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "screen_opportunities",
        "description": "Unified cross-signal multi-factor screener joining specialist consensus, deduplicated upcoming catalysts, ATM options implied move %, valuation/short interest, recent discretionary insider buys, and elite 13F adds in ONE compact call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sector": {"type": "string", "description": "Optional sector filter (e.g. Healthcare, Information Technology, Energy, Crypto)."},
                "direction": {"type": "string", "enum": ["all", "bullish", "bearish"], "default": "all"},
                "min_abs_score": {"type": "number", "default": 0.25, "minimum": 0.0, "maximum": 1.0},
                "min_desks": {"type": "integer", "default": 4, "minimum": 1, "maximum": 14},
                "catalyst_within_days": {"type": "integer", "minimum": 1, "maximum": 120, "description": "Optional: require an upcoming catalyst within N days."},
                "event_type": {"type": "string", "enum": ["all", "earnings", "clinical_readout", "s3_shelf"], "default": "all"},
                "only_liquid_options": {"type": "boolean", "default": False, "description": "If true, requires live liquid options chain data."},
                "has_insider_buys": {"type": "boolean", "default": False, "description": "If true, requires recent discretionary Form 4 insider buys."},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]

ALLOWED_TOOL_NAMES = {t["name"] for t in TOOL_DEFINITIONS}


class BudFoxReadOnlyMCP:
    """Zero-dependency JSON-RPC 2.0 MCP Stdio server with immutable Postgres audit logging."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        user_handle: str = "bud",
        allow_portfolio_read: bool = True,
    ) -> None:
        self._s = settings
        self._db = db
        self._handle = user_handle.strip().lower()
        self._allow_portfolio_read = allow_portfolio_read
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "get_morning_briefing": self._tool_briefing,
            "get_consensus_signals": self._tool_consensus,
            "get_stock_dossier": self._tool_stock_dossier,
            "compare_tickers": self._tool_compare,
            "get_desk_market_views": self._tool_market_views,
            "get_upcoming_catalysts": self._tool_catalysts,
            "search_sec_filings": self._tool_sec_filings,
            "scan_insider_buys": self._tool_insiders,
            "scan_elite_13f": self._tool_13f,
            "get_options_chain": self._tool_options,
            "get_earnings_transcripts": self._tool_transcripts,
            "find_regime_analogs": self._tool_regime_analogs,
            "run_thematic_basket_lab": self._tool_thematic_lab,
            "get_model_portfolios": self._tool_models,
            "get_watchlists": self._tool_watchlists,
            "screen_opportunities": self._tool_screen_opportunities,
        }

    def _audit(self, tool_name: str, args: dict[str, Any], status: str, latency_ms: int, err: str | None = None) -> None:
        try:
            with self._db.connection() as conn:
                conn.execute(
                    """
                    INSERT INTO mcp_audit_log (transport, user_handle, tool_name, args_json, status, latency_ms, error_message)
                    VALUES ('stdio_ssh', %s, %s, %s::jsonb, %s, %s, %s)
                    """,
                    (self._handle, tool_name, json.dumps(args or {}, default=_json_default)[:2000], status, latency_ms, err[:400] if err else None),
                )
                conn.commit()
        except Exception:  # noqa: BLE001
            pass

    def _tool_briefing(self, args: dict[str, Any]) -> dict[str, Any]:
        inc_wl = bool(args.get("include_watchlists") or False)
        br = build_morning_briefing(self._db, self._s, user_handle=self._handle)
        if not self._allow_portfolio_read:
            br.pop("alpaca_accounts", None)
        else:
            alp = br.get("alpaca_accounts") or {}
            br["alpaca_accounts"] = {
                "configured_count": alp.get("configured_count"),
                "combined_equity_usd": alp.get("combined_equity_usd"),
                "combined_day_pnl_usd": alp.get("combined_day_pnl_usd"),
                "total_open_positions": alp.get("total_open_positions"),
                "slots": [
                    {
                        "slot": a.get("slot"),
                        "bound_model": a.get("bound_model"),
                        "equity_usd": a.get("equity_usd"),
                        "day_pnl_usd": a.get("day_pnl_usd"),
                        "open_positions": a.get("open_positions"),
                    }
                    for a in alp.get("accounts", [])
                    if a.get("configured")
                ],
            }
        # Trim verbose approval payloads & summarize watchlists unless explicitly requested
        for a in br.get("pending_approvals") or []:
            a.pop("proposed_structure", None)
        if not inc_wl:
            raw_wls = br.pop("watchlists", []) or []
            wl_summaries = []
            for wl in raw_wls:
                items = wl.get("items") or []
                movers = sorted(
                    [i for i in items if i.get("ret_5d_pct") is not None],
                    key=lambda i: abs(float(i["ret_5d_pct"])),
                    reverse=True,
                )[:3]
                wl_summaries.append(
                    {
                        "name": wl.get("name"),
                        "count": len(items),
                        "top_5d_movers": [
                            {"ticker": m.get("ticker"), "ret_5d_pct": m.get("ret_5d_pct"), "score": m.get("consensus_score")}
                            for m in movers
                        ],
                    }
                )
            br["watchlists_summary"] = wl_summaries
        return br

    def _tool_consensus(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        direction = str(args.get("direction") or "all").lower()
        sector = (args.get("sector") or "").strip()
        min_abs = float(args.get("min_abs_score") or 0.0)
        min_desks = max(1, min(14, int(args.get("min_desks") if args.get("min_desks") is not None else 3)))
        only_qual = bool(args.get("only_qualifying") or False)
        sort_by = str(args.get("sort_by") or "abs_score").lower()
        limit = max(1, min(100, int(args.get("limit") or 25)))

        order_sql = {
            "abs_score": "ABS(s.consensus_score) DESC, s.desks_reporting DESC",
            "conviction": "(ABS(s.consensus_score) * LN(GREATEST(2, s.desks_reporting))) DESC",
            "desks": "s.desks_reporting DESC, ABS(s.consensus_score) DESC",
        }.get(sort_by, "ABS(s.consensus_score) DESC")

        with self._db.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (self._handle,)).fetchone()
            if not u:
                return []
            where = ["s.user_id = %s", "ABS(s.consensus_score) >= %s", "s.desks_reporting >= %s"]
            params: list[Any] = [u["id"], min_abs, min_desks]
            if direction == "bullish":
                where.append("s.consensus_score > 0")
            elif direction == "bearish":
                where.append("s.consensus_score < 0")
            if sector:
                where.append("s.sector = %s")
                params.append(sector)
            if only_qual:
                where.append("s.qualifies_for_structuring = true")
            rows = conn.execute(
                f"""
                SELECT s.ticker, s.name, s.sector, s.bullish_desks, s.bearish_desks,
                       s.desks_reporting, s.consensus_score::float8 AS consensus_score,
                       s.qualifies_for_structuring,
                       b.close::float8 AS latest_close
                FROM v_user_consensus_signals s
                LEFT JOIN LATERAL (SELECT close FROM market_bars_1m WHERE company_id = s.company_id ORDER BY ts DESC LIMIT 1) b ON true
                WHERE {' AND '.join(where)}
                ORDER BY {order_sql}
                LIMIT %s
                """,
                [*params, limit],
            ).fetchall()
        return [dict(r) for r in rows]

    def _tool_stock_dossier(self, args: dict[str, Any]) -> dict[str, Any]:
        sym = str(args.get("ticker") or "").strip().upper()
        if not sym:
            raise ValueError("ticker is required")
        with self._db.connection() as conn:
            comp = conn.execute(
                "SELECT id, ticker, name, sector, industry, is_etf, market_cap_usd, adv_usd_20d FROM companies WHERE ticker = %s",
                (sym,),
            ).fetchone()
            if not comp:
                raise ValueError(f"Ticker '{sym}' not found in Bud Fox universe")
            cid = int(comp["id"])
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (self._handle,)).fetchone()
            con_row = (
                conn.execute(
                    """
                    SELECT consensus_score::float8 AS score, bullish_desks, bearish_desks,
                           desks_reporting, qualifies_for_structuring
                    FROM v_user_consensus_signals WHERE user_id = %s AND company_id = %s
                    """,
                    (u["id"], cid),
                ).fetchone()
                if u
                else None
            )
            px = conn.execute(
                "SELECT close::float8 AS close, ts::date AS d FROM market_bars_1m WHERE company_id = %s ORDER BY ts DESC LIMIT 1",
                (cid,),
            ).fetchone()
            verdicts = conn.execute(
                """
                SELECT v.desk_code, dr.name AS desk_name, dr.category, v.stance,
                       v.confidence::float8 AS confidence, v.verified_provenance,
                       v.summary, v.invalidation_rule, v.as_of_ts
                FROM v_latest_fresh_verdicts v
                JOIN desk_registry dr ON dr.code = v.desk_code
                WHERE v.company_id = %s
                ORDER BY (v.desk_code = 'bear_critic') DESC, ABS(v.stance * v.confidence) DESC
                """,
                (cid,),
            ).fetchall()

            # If ticker is outside user's pack filter, still compute transparent universe consensus from verified verdicts
            consensus_dict: dict[str, Any] | None = None
            if con_row:
                consensus_dict = {**dict(con_row), "in_user_packs": True}
            elif verdicts:
                v_list = [dict(v) for v in verdicts]
                num = sum((int(v["stance"]) / 2.0) * float(v["confidence"] or 0.5) for v in v_list)
                den = sum(float(v["confidence"] or 0.5) for v in v_list) or 1.0
                consensus_dict = {
                    "score": round(num / den, 4),
                    "bullish_desks": sum(1 for v in v_list if int(v["stance"]) > 0),
                    "bearish_desks": sum(1 for v in v_list if int(v["stance"]) < 0),
                    "desks_reporting": len(v_list),
                    "qualifies_for_structuring": False,
                    "in_user_packs": False,
                }

            events = conn.execute(
                """
                SELECT DISTINCT ON (event_type, CASE WHEN event_type = 'earnings' THEN 'next' ELSE external_id END)
                       event_date, event_type, title, is_binary
                FROM corporate_events WHERE company_id = %s AND event_date >= CURRENT_DATE
                ORDER BY event_type, CASE WHEN event_type = 'earnings' THEN 'next' ELSE external_id END,
                         (external_id LIKE 'fmp_earn_%%') DESC, event_date ASC
                LIMIT 6
                """,
                (cid,),
            ).fetchall()

            snap = conn.execute(
                """
                SELECT source_vendor, snapshot_kind, payload, as_of_ts
                FROM evidence_snapshots
                WHERE company_id = %s
                  AND (
                      (source_vendor IN ('yahoo_free', 'yfinance_enrichment') AND snapshot_kind = 'fundamentals_short_news')
                      OR (source_vendor = 'crypto_free' AND snapshot_kind = 'crypto_market_intel')
                  )
                ORDER BY as_of_ts DESC LIMIT 1
                """,
                (cid,),
            ).fetchone()
            fmp_snap = conn.execute(
                """
                SELECT payload, as_of_ts FROM evidence_snapshots
                WHERE company_id = %s AND source_vendor = 'fmp_stable' AND snapshot_kind = 'fmp_street_intel'
                ORDER BY as_of_ts DESC LIMIT 1
                """,
                (cid,),
            ).fetchone()

            metrics_out: dict[str, Any] | None = None
            if snap and isinstance(snap["payload"], dict):
                pl = dict(snap["payload"])
                # Strip verbose raw news arrays so metrics_snapshot stays crisp
                pl.pop("recent_news", None)
                pl.pop("news", None)
                metrics_out = {
                    "source_vendor": snap["source_vendor"],
                    "as_of_ts": snap["as_of_ts"],
                    "metrics": pl,
                }
            if fmp_snap and isinstance(fmp_snap["payload"], dict):
                fpl = fmp_snap["payload"]
                street_brief = {
                    k: fpl.get(k)
                    for k in ("forward_estimates", "pt_summary", "recent_grades_90d")
                    if fpl.get(k) is not None
                }
                if metrics_out is None:
                    metrics_out = {"source_vendor": "fmp_stable", "as_of_ts": fmp_snap["as_of_ts"], "metrics": street_brief}
                else:
                    metrics_out["fmp_street_intel"] = street_brief

            insiders = conn.execute(
                """
                SELECT MAX(transaction_date) AS transaction_date, insider_name, MAX(insider_title) AS insider_title,
                       tx_code, ROUND(COALESCE(SUM(dollar_value_usd), 0)::NUMERIC, 2)::float8 AS dollar_value_usd,
                       BOOL_OR(is_10b5_1) AS is_10b5_1, COUNT(*) AS tranches
                FROM insider_transactions WHERE company_id = %s
                GROUP BY insider_name, tx_code, accession_number
                ORDER BY MAX(transaction_date) DESC NULLS LAST LIMIT 5
                """,
                (cid,),
            ).fetchall()

            holders_13f = conn.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (fund_cik, put_call)
                           fund_name, fund_style, report_date, value_usd, shares, put_call,
                           pct_of_fund::float8 AS pct_of_fund, qoq_shares_pct::float8 AS qoq_shares_pct,
                           position_action
                    FROM institutional_holdings_13f
                    WHERE company_id = %s
                    ORDER BY fund_cik, put_call, report_date DESC
                )
                SELECT * FROM latest
                ORDER BY value_usd DESC NULLS LAST
                LIMIT 6
                """,
                (cid,),
            ).fetchall()

            # Optional Tier-1 alpha enrichments (safe if migration not yet populated)
            sec_8k, finra_sv, rev_segs, debt_wall, fda_cliffs = [], [], [], None, []
            try:
                sec_8k = conn.execute(
                    "SELECT filing_date, event_category, severity_flag, items_json, headline FROM sec_8k_events WHERE company_id = %s ORDER BY filing_date DESC LIMIT 5",
                    (cid,),
                ).fetchall()
                finra_sv = conn.execute(
                    "SELECT trade_date, short_vol_ratio_pct::float8 AS short_vol_ratio_pct, ratio_20d_avg::float8 AS ratio_20d_avg, ratio_zscore::float8 AS ratio_zscore FROM finra_short_volume_daily WHERE company_id = %s ORDER BY trade_date DESC LIMIT 5",
                    (cid,),
                ).fetchall()
                rev_segs = conn.execute(
                    "SELECT DISTINCT ON (segment_type) segment_type, period_date, china_pct::float8 AS china_pct, us_pct::float8 AS us_pct, top_segment_name, top_segment_pct::float8 AS top_segment_pct, segments_json->'pct' AS mix_pct FROM company_revenue_segments WHERE company_id = %s ORDER BY segment_type, period_date DESC",
                    (cid,),
                ).fetchall()
                debt_wall = conn.execute(
                    "SELECT filing_date, total_scheduled_usd::float8 AS total_scheduled_usd, due_24m_usd::float8 AS due_24m_usd, pct_due_within_24m::float8 AS pct_due_within_24m, near_term_wall_flag, maturity_schedule_json FROM company_debt_maturity_wall WHERE company_id = %s",
                    (cid,),
                ).fetchone()
                fda_cliffs = conn.execute(
                    "SELECT drug_name, active_ingredient, earliest_patent_expiry, exclusivity_expiry, patent_count FROM fda_patent_cliffs WHERE company_id = %s ORDER BY earliest_patent_expiry ASC NULLS LAST LIMIT 5",
                    (cid,),
                ).fetchall()
            except Exception:  # noqa: BLE001
                pass

        out_dossier: dict[str, Any] = {
            "company": dict(comp),
            "latest_price": dict(px) if px else None,
            "consensus": consensus_dict,
            "verdicts": [dict(v) for v in verdicts],
            "upcoming_catalysts": [dict(e) for e in events],
            "metrics_snapshot": metrics_out,
            "recent_insiders": [dict(i) for i in insiders],
            "top_13f_holders": [dict(h) for h in holders_13f],
        }
        if sec_8k:
            out_dossier["recent_8k_events"] = [dict(r) for r in sec_8k]
        if finra_sv:
            out_dossier["finra_short_volume"] = [dict(r) for r in finra_sv]
        if rev_segs:
            out_dossier["revenue_segments"] = [dict(r) for r in rev_segs]
        if debt_wall:
            out_dossier["debt_maturity_wall"] = dict(debt_wall)
        if fda_cliffs:
            out_dossier["fda_patent_cliffs"] = [dict(r) for r in fda_cliffs]
        return out_dossier

    def _tool_compare(self, args: dict[str, Any]) -> dict[str, Any]:
        tickers = args.get("tickers") or []
        days = int(args.get("days") or 180)
        res = compare_tickers(self._db, tickers, user_handle=self._handle, days=days)
        res.pop("normalized_series", None)
        return res

    def _tool_market_views(self, args: dict[str, Any]) -> dict[str, Any]:
        inc_ex = bool(args.get("include_examples") or False)
        mv = fetch_desks_market_views(self._db)
        if not inc_ex:
            for d in mv.get("desks", []):
                d.pop("top_bulls", None)
                d.pop("top_bears", None)
                d.pop("takeaways", None)
        try:
            with self._db.connection() as conn:
                cot = conn.execute(
                    """
                    SELECT DISTINCT ON (symbol_alias)
                           symbol_alias, asset_class, report_date,
                           lev_money_net, net_pct_oi::float8 AS net_pct_oi,
                           lev_net_3y_pctile::float8 AS lev_net_3y_pctile
                    FROM cftc_cot_weekly
                    ORDER BY symbol_alias, report_date DESC
                    """
                ).fetchall()
            if cot:
                mv["cftc_cot_positioning"] = [dict(r) for r in cot]
        except Exception:  # noqa: BLE001
            pass
        return mv

    def _tool_catalysts(self, args: dict[str, Any]) -> dict[str, Any]:
        return list_upcoming_catalysts(
            self._db,
            user_handle=self._handle,
            days=int(args.get("days") or 30),
            event_type=str(args.get("event_type") or "all"),
            sector=str(args.get("sector") or "all"),
            only_held=bool(args.get("only_held") or False),
            limit=int(args.get("limit") or 35),
        )

    def _tool_sec_filings(self, args: dict[str, Any]) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()
        form = (args.get("form") or "").strip().upper() or None
        sector = (args.get("sector") or "").strip() or None
        ticker = (args.get("ticker") or "").strip().upper() or None
        doc_types = args.get("doc_types") or ([form] if form else ["10-K", "10-Q", "8-K"])
        limit = max(1, min(40, int(args.get("limit") or 15)))

        wants_transcripts = "transcript" in doc_types or "all" in doc_types
        wants_sec_only = not wants_transcripts

        # Unified clean schema across both hybrid and FTS paths
        matches: list[dict[str, Any]] = []
        mode = "sec_fts"

        if q and wants_transcripts and not form and not sector and not ticker:
            try:
                from bfc.ingest.sec_intelligence import hybrid_search_filings

                hits = hybrid_search_filings(self._db, q, limit=min(limit * 2, 40))
                seen: set[tuple[str, str, str]] = set()
                for h in hits:
                    dt = str(h.get("doc_type") or "")
                    if "all" not in doc_types and "transcript" in doc_types and not any(x.lower() in dt.lower() for x in doc_types):
                        continue
                    key = (str(h.get("ticker") or ""), dt, str(h.get("doc_date") or ""))
                    if key in seen:
                        continue
                    seen.add(key)
                    matches.append(
                        {
                            "ticker": h.get("ticker"),
                            "doc_type": dt,
                            "filing_date": h.get("doc_date"),
                            "score": h.get("hybrid_score"),
                            "excerpt": str(h.get("excerpt") or "").replace("[[H]]", "").replace("[[/H]]", "")[:420],
                        }
                    )
                    if len(matches) >= limit:
                        break
                if matches:
                    return {"mode": "hybrid_semantic_fts", "query": q, "count": len(matches), "matches": matches}
            except Exception:  # noqa: BLE001
                pass

        # Primary SEC 10-K / 10-Q / 8-K full-text search
        raw = search_sec_filings(
            self._db,
            q=q,
            form_type=form if form else (doc_types[0] if len(doc_types) == 1 and doc_types[0] in ("10-K", "10-Q", "8-K") else None),
            sector=sector,
            limit=min(limit * 2, 60),
        )
        seen_sec: set[tuple[str, str, str]] = set()
        for r in raw.get("results", []):
            if ticker and str(r.get("ticker") or "").upper() != ticker:
                continue
            ft = str(r.get("form_type") or "")
            if wants_sec_only and ft not in doc_types and "all" not in doc_types:
                continue
            key = (str(r.get("ticker") or ""), ft, str(r.get("filing_date") or ""))
            if key in seen_sec:
                continue
            seen_sec.add(key)
            matches.append(
                {
                    "ticker": r.get("ticker"),
                    "company_name": r.get("company_name"),
                    "sector": r.get("sector"),
                    "doc_type": ft,
                    "filing_date": r.get("filing_date"),
                    "score": r.get("rank"),
                    "excerpt": str(r.get("snippet") or "").replace("[[H]]", "").replace("[[/H]]", "")[:420],
                }
            )
            if len(matches) >= limit:
                break
        return {
            "mode": mode,
            "query": q,
            "doc_types": doc_types,
            "corpus_docs": raw.get("corpus_docs"),
            "count": len(matches),
            "matches": matches,
        }

    def _tool_insiders(self, args: dict[str, Any]) -> dict[str, Any]:
        return scan_insider_transactions(
            self._db,
            tx_code="P",
            discretionary_only=True,
            min_value_usd=float(args.get("min_value_usd") if args.get("min_value_usd") is not None else 100000.0),
            sector=args.get("sector") or None,
            limit=max(1, min(50, int(args.get("limit") or 20))),
        )

    def _tool_13f(self, args: dict[str, Any]) -> dict[str, Any]:
        return scan_elite_13f_flows(
            self._db,
            fund_style=args.get("style") or None,
            action=args.get("action") or None,
            sector=args.get("sector") or None,
            ticker=args.get("ticker") or None,
            include_funds=bool(args.get("include_funds") or False),
            limit=max(1, min(60, int(args.get("limit") or 25))),
        )

    def _tool_options(self, args: dict[str, Any]) -> dict[str, Any]:
        res = fetch_trade_lab_chain(self._db, str(args.get("ticker") or ""), user_handle=self._handle)
        if not res:
            raise ValueError(f"Ticker '{args.get('ticker')}' not found")
        spot = res.get("spot_px")
        half_win = max(2, min(15, int(args.get("strikes_around_atm") or 6)))
        exp_filter = (args.get("expiry") or "").strip() or None
        min_dte = args.get("min_dte")
        max_dte = args.get("max_dte")
        today = date.today()

        filtered_expiries = []
        for exp in res.get("expiries", []):
            exp_str = str(exp.get("expiry") or "")
            if exp_filter and exp_str != exp_filter:
                continue
            dte = None
            try:
                dte = (date.fromisoformat(exp_str) - today).days
            except ValueError:
                pass
            if min_dte is not None and dte is not None and dte < int(min_dte):
                continue
            if max_dte is not None and dte is not None and dte > int(max_dte):
                continue
            filtered_expiries.append(
                {
                    "expiry": exp_str,
                    "dte": dte,
                    "implied_move_pct": exp.get("implied_move_pct"),
                    "atm_straddle": exp.get("atm_straddle"),
                    "calls": _center_strikes_around_spot(exp.get("calls") or [], spot, half_win),
                    "puts": _center_strikes_around_spot(exp.get("puts") or [], spot, half_win),
                }
            )
        res["expiries"] = filtered_expiries[:6]
        return res

    def _tool_models(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self._allow_portfolio_read:
            raise PermissionError("Portfolio read scope is disabled for this MCP session.")
        code = (args.get("portfolio_code") or "").strip().lower() or None
        inc_pos = bool(args.get("include_positions", True))
        inc_attr = bool(args.get("include_attribution", False))

        def _fetch_open_positions(pcode: str | None, lim: int = 30) -> list[dict[str, Any]]:
            with self._db.connection() as conn:
                if pcode:
                    rows = conn.execute(
                        """
                        SELECT mp.code AS portfolio_code, c.ticker, c.sector, p.direction,
                               p.structure_kind, p.entry_px::float8 AS entry_price,
                               p.mark_px::float8 AS mark_price,
                               p.allocated_usd::float8 AS allocated_usd,
                               p.shares_or_contracts::float8 AS qty,
                               p.unrealized_pct::float8 AS unrealized_pct,
                               p.unrealized_usd::float8 AS unrealized_usd,
                               p.r_multiple::float8 AS r_multiple,
                               p.stop_px::float8 AS stop_price,
                               p.target_px::float8 AS target_price,
                               p.opened_at, p.structure_spec
                        FROM model_portfolio_positions p
                        JOIN model_portfolios mp ON mp.id = p.portfolio_id
                        JOIN companies c ON c.id = p.company_id
                        WHERE mp.code = %s AND p.status = 'open'
                        ORDER BY p.allocated_usd DESC NULLS LAST
                        LIMIT %s
                        """,
                        (pcode, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT mp.code AS portfolio_code, c.ticker, c.sector, p.direction,
                               p.structure_kind, p.entry_px::float8 AS entry_price,
                               p.mark_px::float8 AS mark_price,
                               p.allocated_usd::float8 AS allocated_usd,
                               p.unrealized_pct::float8 AS unrealized_pct,
                               p.r_multiple::float8 AS r_multiple,
                               p.opened_at
                        FROM model_portfolio_positions p
                        JOIN model_portfolios mp ON mp.id = p.portfolio_id
                        JOIN companies c ON c.id = p.company_id
                        WHERE p.status = 'open'
                        ORDER BY mp.code ASC, ABS(COALESCE(p.unrealized_pct, 0)) DESC
                        LIMIT %s
                        """,
                        (lim,),
                    ).fetchall()
            return [dict(r) for r in rows]

        ov = fetch_model_portfolios_overview(self._db)
        for p in ov.get("portfolios", []):
            p.pop("nav_history", None)

        if code:
            matching = next((p for p in ov.get("portfolios", []) if p.get("code") == code), None)
            risk = compute_model_portfolio_risk(self._db, code)
            out: dict[str, Any] = {"portfolio": matching, "risk": risk}
            if inc_pos:
                out["open_positions"] = _fetch_open_positions(code, lim=40)
            if inc_attr:
                out["attribution"] = compute_portfolio_attribution(self._db, portfolio_code=code)
            return out

        out_all: dict[str, Any] = {"overview": ov}
        if inc_pos:
            out_all["open_positions_sample"] = _fetch_open_positions(None, lim=30)
        if inc_attr:
            out_all["attribution"] = compute_portfolio_attribution(self._db)
        return out_all

    def _tool_watchlists(self, _args: dict[str, Any]) -> list[dict[str, Any]]:
        return list_user_watchlists(self._db, user_handle=self._handle)

    def _tool_transcripts(self, args: dict[str, Any]) -> dict[str, Any]:
        ticker = str(args.get("ticker") or "").strip().upper()
        if not ticker:
            raise ValueError("ticker is required")
        limit = max(1, min(12, int(args.get("limit") or 4)))
        section = str(args.get("section") or "prepared").lower()
        inc_full = bool(args.get("include_full_text") or False)
        max_chars = 10_000 if inc_full else 2_400

        with self._db.connection() as conn:
            comp = conn.execute("SELECT id, ticker FROM companies WHERE ticker = %s", (ticker,)).fetchone()
            if not comp:
                raise ValueError(f"Ticker '{ticker}' not found in Bud Fox universe")
            rows = conn.execute(
                """
                SELECT fiscal_year, fiscal_quarter, report_date, speaker_count, char_count,
                       tone_score::float8 AS tone_score, guidance_raised_flag,
                       uncertainty_hits, key_quotes_json, transcript_text
                FROM earnings_transcripts
                WHERE ticker = %s
                ORDER BY fiscal_year DESC, fiscal_quarter DESC
                LIMIT %s
                """,
                (ticker, limit),
            ).fetchall()

        out_rows = []
        for idx, r in enumerate(rows):
            d = dict(r)
            txt = str(d.pop("transcript_text", "") or "")
            d["excerpt"] = _extract_transcript_excerpt(
                txt,
                section=section,
                max_chars=max_chars if (idx == 0 or not inc_full) else 1_600,
            )
            out_rows.append(d)
        return {"ticker": ticker, "section": section, "count": len(out_rows), "transcripts": out_rows}

    def _tool_regime_analogs(self, args: dict[str, Any]) -> dict[str, Any]:
        from bfc.ops.regime_analogs import find_regime_conditioned_analogs

        res = find_regime_conditioned_analogs(
            self._db,
            ticker=str(args.get("ticker") or ""),
            window_days=int(args.get("window_days") or 60),
            top_k=int(args.get("top_k") or 10),
        )
        res.pop("current_path", None)
        res.pop("forward_fan_cone", None)
        for a in res.get("top_analogs", []):
            a.pop("fwd_path", None)
        return res

    def _tool_thematic_lab(self, args: dict[str, Any]) -> dict[str, Any]:
        from bfc.ops.thematic_lab import run_all_themes_leaderboard, run_thematic_basket_tournament

        code = str(args.get("basket_code") or "leaderboard").strip().lower()
        years = max(1, min(10, int(args.get("years") or 5)))
        if code in ("", "leaderboard", "all"):
            res = run_all_themes_leaderboard(self._db, years=years, user_handle=self._handle)
            res["methodology_note"] = "Exploratory backtest using current basket constituents; strategy proxies are illustrative."
            return res
        res = run_thematic_basket_tournament(self._db, basket_code=code, years=years, user_handle=self._handle)
        res.pop("baseline_curve", None)
        res.pop("winner_curve", None)
        for s in res.get("strategies", []):
            s.pop("curve", None)
        return res

    def _tool_screen_opportunities(self, args: dict[str, Any]) -> dict[str, Any]:
        """Cross-signal multi-factor screener joining consensus, catalysts, options, insiders & 13F."""
        sector = (args.get("sector") or "").strip() or None
        direction = str(args.get("direction") or "all").lower()
        min_abs = float(args.get("min_abs_score") if args.get("min_abs_score") is not None else 0.25)
        min_desks = max(1, min(14, int(args.get("min_desks") if args.get("min_desks") is not None else 4)))
        cat_days = args.get("catalyst_within_days")
        ev_type = str(args.get("event_type") or "all").lower()
        only_opt = bool(args.get("only_liquid_options") or False)
        only_ins = bool(args.get("has_insider_buys") or False)
        limit = max(1, min(50, int(args.get("limit") or 20)))

        with self._db.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = %s", (self._handle,)).fetchone()
            uid = u["id"] if u else None

            where = [
                "c.is_active = true",
                "COALESCE(v.desks_reporting, 0) >= %s",
                "ABS(COALESCE(v.score, 0)) >= %s",
            ]
            params: list[Any] = [uid, min_desks, min_abs]

            if sector:
                where.append("c.sector = %s")
                params.append(sector)
            if direction == "bullish":
                where.append("v.score > 0")
            elif direction == "bearish":
                where.append("v.score < 0")
            if cat_days is not None:
                where.append("ev.event_date IS NOT NULL AND ev.days_until <= %s")
                params.append(int(cat_days))
                if ev_type != "all":
                    where.append("ev.event_type = %s")
                    params.append(ev_type)
            elif ev_type != "all":
                where.append("ev.event_type = %s")
                params.append(ev_type)
            if only_opt:
                where.append("opt.has_options = true")
            if only_ins:
                where.append("COALESCE(ins.insider_buys_90d, 0) > 0")

            rows = conn.execute(
                f"""
                WITH uni_verdicts AS (
                    SELECT company_id,
                           ROUND((SUM((stance / 2.0) * confidence) / NULLIF(SUM(confidence), 0))::NUMERIC, 4)::float8 AS score,
                           COUNT(*) FILTER (WHERE stance > 0) AS bullish_desks,
                           COUNT(*) FILTER (WHERE stance < 0) AS bearish_desks,
                           COUNT(*) AS desks_reporting
                    FROM v_latest_fresh_verdicts
                    GROUP BY company_id
                )
                SELECT c.ticker, c.name, c.sector,
                       b.close::float8 AS spot_px,
                       COALESCE(us.consensus_score::float8, v.score) AS consensus_score,
                       COALESCE(us.bullish_desks, v.bullish_desks) AS bullish_desks,
                       COALESCE(us.bearish_desks, v.bearish_desks) AS bearish_desks,
                       COALESCE(us.desks_reporting, v.desks_reporting) AS desks_reporting,
                       COALESCE(us.qualifies_for_structuring, false) AS qualifies,
                       ev.event_date AS next_catalyst_date,
                       ev.event_type AS next_catalyst_type,
                       ev.days_until AS next_catalyst_days,
                       opt.has_options,
                       opt.nearest_expiry,
                       snap.short_pct_float,
                       snap.forward_pe,
                       ins.insider_buys_90d,
                       ins.insider_buy_usd_90d,
                       f13.funds_adding_13f
                FROM companies c
                JOIN uni_verdicts v ON v.company_id = c.id
                LEFT JOIN v_user_consensus_signals us ON us.company_id = c.id AND us.user_id = %s
                LEFT JOIN LATERAL (
                    SELECT close FROM market_bars_1m WHERE company_id = c.id ORDER BY ts DESC LIMIT 1
                ) b ON true
                LEFT JOIN LATERAL (
                    SELECT event_date, event_type, (event_date - CURRENT_DATE) AS days_until
                    FROM corporate_events
                    WHERE company_id = c.id AND event_date >= CURRENT_DATE
                    ORDER BY event_date ASC, (external_id LIKE 'fmp_earn_%%') DESC
                    LIMIT 1
                ) ev ON true
                LEFT JOIN LATERAL (
                    SELECT true AS has_options, MIN(expiry_date) AS nearest_expiry
                    FROM options_chain_snapshots
                    WHERE company_id = c.id AND expiry_date >= CURRENT_DATE AND open_interest > 0
                    HAVING COUNT(*) >= 4
                ) opt ON true
                LEFT JOIN LATERAL (
                    SELECT (payload->'short_interest'->>'short_pct_of_float')::float8 AS short_pct_float,
                           (payload->'fundamentals_and_estimates'->>'forward_pe')::float8 AS forward_pe
                    FROM evidence_snapshots
                    WHERE company_id = c.id AND source_vendor = 'yahoo_free' AND snapshot_kind = 'fundamentals_short_news'
                    ORDER BY as_of_ts DESC LIMIT 1
                ) snap ON true
                LEFT JOIN LATERAL (
                    SELECT COUNT(DISTINCT accession_number) AS insider_buys_90d,
                           ROUND(COALESCE(SUM(dollar_value_usd), 0)::NUMERIC, 0)::float8 AS insider_buy_usd_90d
                    FROM insider_transactions
                    WHERE company_id = c.id AND tx_code = 'P' AND NOT is_10b5_1
                      AND COALESCE(transaction_date, filing_date) >= CURRENT_DATE - 90
                ) ins ON true
                LEFT JOIN LATERAL (
                    SELECT COUNT(DISTINCT fund_cik) FILTER (WHERE position_action IN ('NEW', 'INCREASED')) AS funds_adding_13f
                    FROM institutional_holdings_13f
                    WHERE company_id = c.id
                ) f13 ON true
                WHERE {' AND '.join(where)}
                ORDER BY ABS(COALESCE(us.consensus_score::float8, v.score)) DESC,
                         COALESCE(us.desks_reporting, v.desks_reporting) DESC
                LIMIT %s
                """,
                [*params, limit],
            ).fetchall()

        return {
            "filters": {
                "sector": sector,
                "direction": direction,
                "min_abs_score": min_abs,
                "min_desks": min_desks,
                "catalyst_within_days": cat_days,
                "event_type": ev_type,
                "only_liquid_options": only_opt,
                "has_insider_buys": only_ins,
            },
            "count": len(rows),
            "opportunities": [dict(r) for r in rows],
        }

    def handle_jsonrpc(self, req: dict[str, Any]) -> dict[str, Any] | None:
        """Processes a single JSON-RPC 2.0 MCP request; returns None for notifications."""
        method = str(req.get("method") or "")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto if client_proto in ("2024-11-05", "2025-03-26") else PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools = [
                t
                for t in TOOL_DEFINITIONS
                if self._allow_portfolio_read or t["name"] != "get_model_portfolios"
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_args, dict):
                tool_args = {}

            t0 = time.monotonic()
            if tool_name not in ALLOWED_TOOL_NAMES or tool_name not in self._handlers:
                self._audit(tool_name, tool_args, "denied", 0, "Unknown or forbidden tool")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Tool '{tool_name}' is not allowed on this read-only MCP server."},
                }
            try:
                out = self._handlers[tool_name](tool_args)
                ms = int((time.monotonic() - t0) * 1000)
                self._audit(tool_name, tool_args, "ok", ms)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": _safe_dumps(out)}],
                        "isError": False,
                    },
                }
            except PermissionError as exc:
                ms = int((time.monotonic() - t0) * 1000)
                self._audit(tool_name, tool_args, "denied", ms, str(exc))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Permission denied: {exc}"}], "isError": True},
                }
            except Exception as exc:  # noqa: BLE001
                ms = int((time.monotonic() - t0) * 1000)
                self._audit(tool_name, tool_args, "error", ms, str(exc))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Error executing {tool_name}: {exc}"}], "isError": True},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method '{method}' not found"},
        }

    def serve_stdio(self, inp: TextIO = sys.stdin, out: TextIO = sys.stdout) -> None:
        """Main blocking newline-delimited JSON-RPC stdio loop."""
        for raw_line in inp:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
                out.write(json.dumps(resp) + "\n")
                out.flush()
                continue
            if not isinstance(req, dict):
                continue
            resp = self.handle_jsonrpc(req)
            if resp is not None:
                out.write(json.dumps(resp, default=_json_default) + "\n")
                out.flush()
