#!/usr/bin/env python3
"""Generates the up-to-date Bud Fox Capital Operator's Quick-Start Primer PDF via headless Chrome."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_PDF = REPO_ROOT / "bfc" / "web" / "static" / "Bud_Fox_Capital_Quick_Start_Primer.pdf"
SANDBOX_PDF = Path("/Users/hansolo/sandbox/Bud_Fox_Capital_Quick_Start_Primer.pdf")

HTML_DOC = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>Bud Fox Capital — Operator's Quick-Start Primer (v2)</title>
<style>
  @page { size: letter; margin: 0.45in 0.5in; }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #0f172a;
    background: #ffffff;
    font-size: 9.6pt;
    line-height: 1.42;
    margin: 0;
  }
  .banner {
    background: linear-gradient(135deg, #071422 0%, #10263f 100%);
    color: #f8fafc;
    padding: 18px 22px;
    border-radius: 10px;
    border-bottom: 4px solid #d4a448;
    margin-bottom: 14px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .banner h1 { margin: 0; font-size: 18pt; letter-spacing: 0.4px; color: #f5c249; }
  .banner .sub { font-size: 9.2pt; color: #cbd5e1; margin-top: 3px; }
  .banner .meta { text-align: right; font-size: 8.5pt; color: #94a3b8; }
  .kpi-row {
    display: grid;
    grid-template-columns: repeat(6, 1fr);
    gap: 8px;
    margin-bottom: 14px;
  }
  .kpi {
    background: #f8fafc;
    border: 1px solid #cbd5e1;
    border-top: 3px solid #0f2942;
    border-radius: 6px;
    padding: 7px 8px;
    text-align: center;
  }
  .kpi .v { font-size: 12pt; font-weight: 800; color: #0f2942; }
  .kpi .l { font-size: 7.4pt; color: #475569; text-transform: uppercase; letter-spacing: 0.3px; margin-top: 2px; }
  h2 {
    font-size: 11.5pt;
    color: #0f2942;
    border-bottom: 2px solid #d4a448;
    padding-bottom: 3px;
    margin: 14px 0 8px 0;
    text-transform: uppercase;
    letter-spacing: 0.4px;
  }
  h3 { font-size: 9.8pt; color: #1e3a5f; margin: 8px 0 4px 0; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  .grid-3 { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 10px; }
  .box {
    background: #f8fafc;
    border: 1px solid #dbe4ee;
    border-radius: 7px;
    padding: 9px 11px;
  }
  .box-gold {
    background: #fffbeb;
    border: 1px solid #f5c249;
    border-left: 4px solid #d4a448;
    border-radius: 7px;
    padding: 9px 11px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 8.6pt; margin: 6px 0 10px 0; }
  th { background: #0f2942; color: #f8fafc; text-align: left; padding: 5px 7px; font-weight: 700; }
  td { border-bottom: 1px solid #e2e8f0; padding: 4.5px 7px; vertical-align: top; }
  tr:nth-child(even) td { background: #f8fafc; }
  .pill {
    display: inline-block;
    padding: 1px 6px;
    border-radius: 4px;
    font-size: 7.5pt;
    font-weight: 700;
    background: #e2e8f0;
    color: #0f172a;
  }
  .pill-bull { background: #dcfce7; color: #166534; }
  .pill-bear { background: #fee2e2; color: #991b1b; }
  .pill-gold { background: #fef3c7; color: #92400e; }
  ul { margin: 4px 0; padding-left: 16px; }
  li { margin-bottom: 3px; }
  .code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 8pt;
    background: #0f172a;
    color: #e2e8f0;
    padding: 7px 10px;
    border-radius: 6px;
    white-space: pre;
    overflow: hidden;
  }
  .page-break { page-break-before: always; }
  .foot { font-size: 7.8pt; color: #64748b; text-align: center; margin-top: 12px; border-top: 1px solid #e2e8f0; padding-top: 6px; }
</style>
</head>
<body>

<div class="banner">
  <div>
    <h1>BUD FOX CAPITAL — OPERATOR'S QUICK-START PRIMER</h1>
    <div class="sub">Autonomous 25-Desk Multi-Agent Investment Research, Regime Quant &amp; Paper-Trading Terminal</div>
  </div>
  <div class="meta">
    <div><strong>https://budfox.capital</strong></div>
    <div>Edition v2.0 · December 2026</div>
    <div>Invite-Only · Google OAuth &amp; Locked SSH MCP</div>
  </div>
</div>

<div class="kpi-row">
  <div class="kpi"><div class="v">771</div><div class="l">Active Symbols</div></div>
  <div class="kpi"><div class="v">25</div><div class="l">Specialist Desks</div></div>
  <div class="kpi"><div class="v">15 Yrs</div><div class="l">Daily Prices (2.44M)</div></div>
  <div class="kpi"><div class="v">20 Yrs</div><div class="l">FRED Macro Regimes</div></div>
  <div class="kpi"><div class="v">24,649</div><div class="l">Call Transcripts</div></div>
  <div class="kpi"><div class="v">3 × $100K</div><div class="l">Live Alpaca Paper</div></div>
</div>

<h2>1. How Bud Fox Capital Thinks (3-Tier Architecture)</h2>
<div class="grid-3">
  <div class="box">
    <h3>Tier 1 · Deterministic Data Warehouse</h3>
    <p>Zero-LLM ingestion gathers <strong>15Y daily &amp; 1H intraday prices</strong>, <strong>10Y XBRL GAAP financials</strong>, <strong>10Y full-text 10-K/10-Q/S-3/8-K filings</strong> + <strong>pgvector</strong> semantic chunks, <strong>24,649 earnings call transcripts</strong>, <strong>45 elite 13F funds (256K holdings)</strong>, <strong>13D/13G activist stakes</strong>, <strong>Form 4 insiders</strong>, <strong>499 live options chains</strong>, and <strong>24M SEC FTD z-scores</strong>.</p>
  </div>
  <div class="box">
    <h3>Tier 2 · 25 Independent Specialist Desks</h3>
    <p>Instead of asking one generic AI "buy or sell?", each ticker is independently analyzed by up to 25 specialist desks (Fundamentals, Technicals, Options Vol, Earnings/Transcripts, Biotech Clinical/Runway, Crypto On-Chain/Perps, Fixed Income/Refi, Insider/13F, Supply-Chain Peers, and a mandatory <strong>Bear Critic</strong> skeptic). Every quote is <strong>SHA-256 provenance-verified</strong>.</p>
  </div>
  <div class="box">
    <h3>Tier 3 · Regime-Aware Consensus &amp; Execution</h3>
    <p>Deterministic weighted consensus combines desk votes with <strong>20Y credit-spread velocity</strong>, <strong>company-specific refi-risk</strong>, and an <strong>Anti-Capitulation Bottom Guardrail</strong> (so the engine won't blindly chase shorts at washout lows). Qualifying setups route to automated Model Portfolios or your human-gated approval queue.</p>
  </div>
</div>

<h2>2. Your 5-Minute Daily Operator Routine</h2>
<div class="grid-2">
  <div class="box-gold">
    <h3>Morning Check-In (8:30 – 9:30 AM ET)</h3>
    <ul>
      <li><strong>1. Briefing &amp; Watchlists:</strong> Read the 60-second Executive Briefing — Macro Regime &amp; Spread Phase, 3 Alpaca accounts, Top Bulls/Bears, 7-day Catalysts, and top-bar Alert Bell.</li>
      <li><strong>2. Trade Approvals (Manual Account #2):</strong> Review any human-gated options spreads or equity setups; click <strong>Approve</strong> to route directly to Alpaca #2 or <strong>Reject</strong> to skip.</li>
      <li><strong>3. Search Any Ticker (Top Bar):</strong> Open <strong>Stock View</strong> for the full dossier: 15Y chart, 25-desk perspectives, <strong>Earnings Call Transcripts</strong>, <strong>Credit Refi-Risk Score</strong>, 8Q EPS surprises, 13D/13G stakes, and live options surface.</li>
    </ul>
  </div>
  <div class="box">
    <h3>Research &amp; Quant Discovery (Anytime)</h3>
    <ul>
      <li><strong>✦ Ask Bud Copilot (Top-Right):</strong> Chat directly with your grounded research copilot; every ticker citation is clickable into Stock View.</li>
      <li><strong>Trade Lab:</strong> Pull live options chains, inspect ATM implied move %, visualize Bull Call / Bear Put / Iron Condor SVG payoff diagrams, and route directly to Alpaca #2.</li>
      <li><strong>Thematic Baskets &amp; Regime Analogs:</strong> Compare 8 Goldman-style thematic baskets across 6 desk-weight strategies, or test any chart pattern "apples-to-apples" against 20Y credit/macro regimes.</li>
    </ul>
  </div>
</div>

<h2>3. Live 3-Account Alpaca Paper Trading Architecture ($300K Total)</h2>
<table>
  <thead>
    <tr><th>Account Slot</th><th>Role &amp; Strategy</th><th>Execution Mode</th><th>What It Trades</th></tr>
  </thead>
  <tbody>
    <tr>
      <td><strong>Account #1</strong> (<code>PA3XXXXX1</code>)</td>
      <td><strong>Highest Alpha — Equities &amp; Options</strong> (<code>big3_options_050</code>)</td>
      <td><span class="pill pill-bull">FULLY AUTOMATED</span></td>
      <td>Top Big-3 conviction setups using atomic Level-3 multi-leg debit spreads + bracketed equity longs/shorts with auto SL/TP.</td>
    </tr>
    <tr>
      <td><strong>Account #2</strong> (<code>PA3XXXXX2</code>)</td>
      <td><strong>My Manual Trades</strong> (<code>manual</code>)</td>
      <td><span class="pill pill-gold">HUMAN-GATED ONLY</span></td>
      <td>Strictly protected from automation. Only executes trades you explicitly approve in <strong>Trade Approvals</strong> or build in <strong>Trade Lab</strong>.</td>
    </tr>
    <tr>
      <td><strong>Account #3</strong> (<code>PA3XXXXX3</code>)</td>
      <td><strong>All Model Portfolios Master Book</strong> (<code>all_models</code>)</td>
      <td><span class="pill pill-bull">FULLY AUTOMATED</span></td>
      <td>Mirrors every unique active equity/short idea across all competing Model Portfolios (Sniper 0.62+, Core Balanced, Biotech, Growth, etc.) at $3,500/symbol.</td>
    </tr>
  </tbody>
</table>

<div class="page-break"></div>

<h2>4. Quant Tools, Macro Context &amp; Self-Improvement Engine</h2>
<div class="grid-2">
  <div class="box">
    <h3>Apples-to-Apples Regime Analogs (Paper Book → Regime Analogs)</h3>
    <p>Identical chart patterns behave differently across credit cycles. Bud Fox matches any ticker's 20–90D trajectory across <strong>15 years of prices</strong> conditioned on <strong>20 years of HY OAS level, 20D credit-spread velocity, distance from 1Y spread peak, VIX, 10Y-2Y curve, Fed Funds, and S&amp;P 500 vs. 200D stretch</strong>.</p>
    <ul>
      <li>Compares <strong>Raw Chart Only</strong> vs. <strong>Apples-to-Apples Macro-Adjusted</strong> 20D/60D/120D median returns, win rates, and drawdowns.</li>
      <li>Separates 500 bps <em>widening panic</em> from 500 bps <em>post-peak healing</em>.</li>
      <li>Includes a <strong>10-Year Cross-Regime Setup Backtester</strong> slicing pullbacks, 52W breakouts, and oversold bounces across all 4 macro regimes.</li>
    </ul>
  </div>
  <div class="box">
    <h3>Goldman-Style Thematic Baskets (Paper Book → Thematic Baskets)</h3>
    <p>Tracks <strong>8 institutional themes</strong> (<code>BFCXAI</code> AI Compute, <code>BFCXPWR</code> Power/Nuclear/Defense, <code>BFCXBIO</code> GLP-1/Biotech, <code>BFCXQLT</code> Quality Compounders, <code>BFCXFIN</code> Financials/Credit, <code>BFCXCYB</code> Cloud/Cyber, <code>BFCXCON</code> Consumer/Travel, <code>BFCXCRY</code> Crypto) over 1Y–10Y horizons.</p>
    <ul>
      <li>Automatically runs a <strong>6-strategy desk-weight tournament</strong> per theme (Equal-Weight, Balanced Multi-Desk, Technicals/Momentum Only, Fundamentals Quality Only, Macro-Regime Adaptive, Concentrated Top-5).</li>
      <li>Strictly point-in-time (zero lookahead bias) with multi-line SVG equity curves vs. SPY.</li>
    </ul>
  </div>
</div>

<div class="grid-2" style="margin-top:10px;">
  <div class="box">
    <h3>Self-Improvement Engine (Paper Book → Learning &amp; Calibration)</h3>
    <ul>
      <li><strong>Empirical Desk Calibration:</strong> Scores every desk's out-of-sample Hit Rate, Information Coefficient (IC), Brier Score, and sector edge weekly.</li>
      <li><strong>Confidence Calibration:</strong> Automatically scales raw LLM confidence toward empirical hit probability (fixing LLM overconfidence).</li>
      <li><strong>Closed-Loop Post-Mortem Memory:</strong> Converts stop-outs and large misses/wins into structured rules injected directly into future desk prompts.</li>
      <li><strong>Bayesian Weight Guardrails:</strong> Proposes shrinkage-regularized weight updates once a desk has ≥ 20 resolved calls (1-click Apply).</li>
    </ul>
  </div>
  <div class="box">
    <h3>Credit Refi-Risk &amp; Anti-Capitulation Guardrails</h3>
    <ul>
      <li><strong>Company Refi-Risk Score (0–100):</strong> Computed across 659 equities from 10Y XBRL cash, debt, FCF &amp; S-3/424B5 shelf filings — distinguishing <em>Fortress Net-Cash</em> names (NVDA, MSFT, AAPL) from <em>Acute Funding Stress</em> names (BA, cash-burning biotech).</li>
      <li><strong>Capitulation Index (0–100):</strong> Detects extreme washout zones &amp; post-peak credit healing, warning desks and Bear Critic against max-bearish bottom-shorting and automatically raising Model Portfolio short-entry hurdles.</li>
    </ul>
  </div>
</div>

<h2>5. Reading the Key Numbers &amp; Badges</h2>
<table>
  <thead>
    <tr><th style="width:22%;">Metric / Signal</th><th>Plain-English Meaning</th></tr>
  </thead>
  <tbody>
    <tr><td><strong>Consensus Score (-1 to +1)</strong></td><td>Weighted average of all reporting specialist desks. <strong>≥ +0.50</strong> = high-conviction Bullish; <strong>≤ -0.50</strong> = high-conviction Bearish; <strong>-0.15 to +0.15</strong> = Neutral / Divided.</td></tr>
    <tr><td><strong>Bear Critic &amp; Liq Gate</strong></td><td><strong>Bear Critic</strong> explicitly tries to falsify the bull case. <strong>Liq: PASS</strong> confirms options/equity execution liquidity; <strong>VETO</strong> blocks automated trade routing.</td></tr>
    <tr><td><strong>Verified Provenance</strong></td><td>Every quote cited by an AI desk is deterministically checked verbatim against SHA-256 immutable data receipts to prevent hallucinations.</td></tr>
    <tr><td><strong>SEC QoQ Novelty Score</strong></td><td>"Lazy Prices" language-change score (0–100) comparing consecutive 10-Q/10-K filings; high novelty + rising Risk Δ often precedes earnings surprises.</td></tr>
    <tr><td><strong>FTD 60D Z-Score (σ)</strong></td><td>How abnormal a ticker's official SEC Fails-to-Deliver settlement volume is relative to its 60-day baseline (<strong>≥ 3.0σ</strong> flags acute short-settlement stress).</td></tr>
    <tr><td><strong>Transcript Tone (-100 to +100)</strong></td><td>Management prepared remarks &amp; Q&amp;A sentiment score plus explicit <strong>RAISED</strong> guidance detection across 24,649 calls.</td></tr>
  </tbody>
</table>

<h2>6. Connecting Claude Desktop, Cursor or Antigravity (Maximum-Security SSH MCP)</h2>
<p style="margin:4px 0 6px 0;">Bud Fox Capital exposes <strong>15 strictly read-only MCP tools</strong> (zero public HTTP endpoint, zero write/order capability, locked forced-command <code>bfc-mcp</code> Linux user, immutable Postgres audit log). Once your admin adds your SSH public key, drop this into your client's MCP JSON config:</p>
<div class="code">{
  "mcpServers": {
    "bud-fox-capital": {
      "command": "ssh",
      "args": ["-T", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-i", "~/.ssh/budfox_mcp", "bfc-mcp@budfox.capital"]
    }
  }
}</div>
<p style="font-size:8.3pt; color:#475569; margin:5px 0 0 0;"><strong>Available Read-Only MCP Tools (15):</strong> <code>get_morning_briefing</code>, <code>get_consensus_signals</code>, <code>get_stock_dossier</code>, <code>compare_tickers</code>, <code>get_desk_market_views</code>, <code>get_upcoming_catalysts</code>, <code>search_sec_filings</code> (hybrid pgvector), <code>get_earnings_transcripts</code>, <code>scan_insider_buys</code>, <code>scan_elite_13f</code>, <code>get_options_chain</code>, <code>find_regime_analogs</code>, <code>run_thematic_basket_lab</code>, <code>get_watchlists</code>, and (if enabled) <code>get_model_portfolios</code>.</p>

<div class="foot">Bud Fox Capital · Private Multi-Agent Research Terminal · All paper trading &amp; research signals are for informational and educational testing purposes only.</div>
</body>
</html>
"""


def main() -> None:
    STATIC_PDF.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False) as tf:
        tf.write(HTML_DOC)
        html_path = Path(tf.name)
    try:
        cmd = [
            CHROME_BIN,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--print-to-pdf-no-header",
            f"--print-to-pdf={STATIC_PDF}",
            html_path.as_uri(),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        shutil.copy2(STATIC_PDF, SANDBOX_PDF)
        print(f"Generated {STATIC_PDF} ({STATIC_PDF.stat().st_size:,} bytes)")
        print(f"Copied    {SANDBOX_PDF} ({SANDBOX_PDF.stat().st_size:,} bytes)")
    finally:
        html_path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
