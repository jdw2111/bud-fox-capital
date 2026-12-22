"""Unit tests for the strict Read-Only MCP Stdio Server."""

from __future__ import annotations

import io
import json

from bfc.config import Settings
from bfc.mcp.server import (
    ALLOWED_TOOL_NAMES,
    BudFoxReadOnlyMCP,
    TOOL_DEFINITIONS,
    _center_strikes_around_spot,
    _extract_transcript_excerpt,
    _safe_dumps,
)
from bfc.ops.scanner import _ACTION_ALIASES, _FUND_STYLE_ALIASES


class _DummyDB:
    """Minimal mock DB for testing MCP protocol framing & security boundaries without Postgres."""

    def connection(self):
        raise RuntimeError("DB should not be touched for protocol/denied-tool checks")


def test_mcp_all_tools_marked_strictly_read_only() -> None:
    assert len(TOOL_DEFINITIONS) == 16
    assert "screen_opportunities" in ALLOWED_TOOL_NAMES
    for t in TOOL_DEFINITIONS:
        ann = t.get("annotations") or {}
        assert ann.get("readOnlyHint") is True
        assert ann.get("destructiveHint") is False
        # Verify zero write/trade/execution tool names ever exist
        for forbidden in ("submit", "order", "approve", "delete", "kill", "execute", "sql", "write"):
            assert forbidden not in t["name"].lower()


def test_mcp_stdio_handshake_and_denied_unknown_tool() -> None:
    srv = BudFoxReadOnlyMCP(Settings(), _DummyDB(), user_handle="bud", allow_portfolio_read=False)  # type: ignore[arg-type]

    # 1. Initialize handshake
    r_init = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    assert r_init is not None
    assert r_init["result"]["serverInfo"]["name"] == "bud-fox-capital-readonly"

    # 2. Notification returns None (no response on stdout)
    assert srv.handle_jsonrpc({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # 3. tools/list hides get_model_portfolios when allow_portfolio_read=False
    r_list = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r_list is not None
    names = {t["name"] for t in r_list["result"]["tools"]}
    assert "get_stock_dossier" in names
    assert "get_model_portfolios" not in names

    # 4. Forbidden / unknown tool call is cleanly rejected with JSON-RPC -32601
    r_deny = srv.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "submit_order", "arguments": {"ticker": "NVDA"}}}
    )
    assert r_deny is not None
    assert "error" in r_deny and r_deny["error"]["code"] == -32601

    # 5. Calling get_model_portfolios when portfolio scope disabled returns Permission denied
    r_perm = srv.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_model_portfolios", "arguments": {}}}
    )
    assert r_perm is not None
    assert r_perm["result"]["isError"] is True
    assert "Permission denied" in r_perm["result"]["content"][0]["text"]


def test_mcp_stdio_stream_loop() -> None:
    srv = BudFoxReadOnlyMCP(Settings(), _DummyDB(), user_handle="bud")  # type: ignore[arg-type]
    inp = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        + "{bad json\n"
    )
    out = io.StringIO()
    srv.serve_stdio(inp=inp, out=out)
    lines = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
    assert len(lines) == 2
    assert lines[0] == {"jsonrpc": "2.0", "id": 10, "result": {}}
    assert lines[1]["error"]["code"] == -32700
    assert "get_morning_briefing" in ALLOWED_TOOL_NAMES


def test_mcp_center_strikes_around_spot_never_misses_atm() -> None:
    contracts = [{"strike": float(s), "mid": 1.0} for s in range(80, 180, 5)]
    centered = _center_strikes_around_spot(contracts, spot=123.28, half_window=4)
    strikes = [c["strike"] for c in centered]
    assert len(strikes) == 8
    assert min(strikes) < 123.28 < max(strikes)
    assert 125.0 in strikes and 120.0 in strikes


def test_mcp_safe_dumps_always_valid_json() -> None:
    huge = {"rows": [{"ticker": f"T{i}", "blob": "x" * 600} for i in range(120)]}
    out = _safe_dumps(huge)
    parsed = json.loads(out)
    assert isinstance(parsed, dict)
    assert len(out) <= 24_000


def test_mcp_transcript_excerpt_strips_safe_harbor_and_supports_qa() -> None:
    sample = (
        "Operator: Good afternoon and welcome to the conference call.\n\n"
        "Investor Relations: Today's call contains forward-looking statements under safe harbor rules.\n\n"
        "CEO: Data center revenue grew 103% YoY with Blackwell demand exceeding supply.\n\n"
        "Question-and-Answer Session: Analyst asked about gross margins into Q4."
    )
    prep = _extract_transcript_excerpt(sample, section="prepared")
    assert prep.startswith("CEO: Data center revenue")
    qa = _extract_transcript_excerpt(sample, section="qa")
    assert "Question-and-Answer" in qa
    assert _FUND_STYLE_ALIASES["biotech"] == "biotech_specialist"
    assert _ACTION_ALIASES["ADD"] == "INCREASED"
