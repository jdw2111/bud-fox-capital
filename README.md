<p align="center">
  <a href="https://bfcap.ai">
    <img src="docs/assets/social-preview.png" alt="Bud Fox Capital — Open-Source Dual-Graph Multi-Agent Investment Research Engine" width="100%"/>
  </a>
</p>

<p align="center">
  <a href="https://github.com/jdw2111/bud-fox-capital/actions/workflows/ci.yml"><img src="https://github.com/jdw2111/bud-fox-capital/actions/workflows/ci.yml/badge.svg" alt="CI Status"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-22c55e.svg" alt="MIT License"/></a>
  <a href="https://bfcap.ai"><img src="https://img.shields.io/badge/Live%20Showcase-bfcap.ai-d4a84b.svg" alt="Live Showcase bfcap.ai"/></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3b82f6.svg" alt="Python 3.12+"/>
  <img src="https://img.shields.io/badge/MCP%20Server-16%20Tools-8b5cf6.svg" alt="16-Tool MCP Server"/>
  <img src="https://img.shields.io/badge/Provenance-98%25%2B%20Verified-10b981.svg" alt="98%+ Verified Provenance"/>
</p>

<h2 align="center">An Open-Source Multi-Agent AI Research Framework for <code>localhost</code> — Without the Echo Chamber.</h2>

<p align="center">
  <a href="https://bfcap.ai"><strong>Explore Live Reference Showcase (No Login) →</strong></a> &nbsp;·&nbsp;
  <a href="docs/Bud_Fox_Capital_Complete_Architecture.pdf"><strong>Architecture Whitepaper (14-Page PDF) →</strong></a> &nbsp;·&nbsp;
  <a href="AGENTS.md"><strong>60-Second AI Setup (AGENTS.md) →</strong></a>
</p>

> **A Starting Point & AI Architecture Framework — Not an Alpha Claim.**
> Bud Fox Capital is **not** a "magic trading bot" and does not try to exhibit turnkey alpha. It is an open-source engineering starting point for investors and developers who want a far more sophisticated, auditable multi-agent AI research architecture — with strict desk information walls, verbatim SHA-256 receipts, deterministic risk gates, and a $0 control harness — ready for your own thesis, data, custom YAML desks, and portfolio rules.

---

## Why Bud Fox Capital Exists

Most "AI stock agent" repos dump a ticker and a handful of headlines into a single prompt — or fan the exact same context out to 5 agents that just agree with each other.

**Bud Fox Capital** gives you a cleaner, institutional-style **starting framework** inside a single **PostgreSQL + TimescaleDB** database:

1. **Strict Desk Information Walls + Omniscient Bear Critic:** Each specialist desk (`Fundamentals`, `Technicals`, `Earnings`, `Options/VRP`, `Short Interest`, `Sentiment`, `US Regional Bank FDIC`, 4 Biotech desks, 3 Crypto desks) sees **only its own evidence domain** — cutting prompt tokens by **~76%** and eliminating multi-agent echo chambers. An omniscient **Bear Critic** is the *only* desk allowed to read all peers simultaneously, acting strictly as a **mathematical brake pedal** (dampening conviction up to 35%, never inflating hype).
2. **98%+ Verified Quote Receipts + a $0 Baseline Harness:** Every cited number is cryptographically sandboxed against prompt injection and checked **verbatim** against SHA-256 SEC EDGAR, FDIC Call Report, and market snapshots. Build **your own custom paper portfolios** (or start from **11 illustrative demo templates**) and benchmark them honestly against a **$0 pure-momentum Control Portfolio** to test whether your custom theses and desks add signal.
3. **Inspect the Reference Deployment (`bfcap.ai`) + 60-Second AI Setup:** Click around a live 1,053-stock reference showcase right now at **[https://bfcap.ai/showcase](https://bfcap.ai/showcase)**, then paste this repo into your favorite AI coding assistant to spin up your own customized framework on `http://localhost:8000` for **~$0.01–$0.02/stock** (or **$0 locally with Ollama**).

---

## 60-Second Localhost Quickstart (Let Your AI Set It Up)

Paste this prompt into **Claude Code, Codex / ChatGPT, Gemini / Antigravity, or Cursor**:

```text
Clone https://github.com/jdw2111/bud-fox-capital, read AGENTS.md, and set up Bud Fox Capital
on http://localhost:8000 for my stocks (NVDA, MSFT, ZION, WAL, LLY, XOM) using my API key.
```

Or run it manually in **4 commands** (requires Docker):

```bash
git clone https://github.com/jdw2111/bud-fox-capital.git
cd bud-fox-capital
cp .env.example .env            # Add ONE key: OpenRouter, Gemini, OpenAI, Anthropic, or Ollama
docker compose up -d --build
docker compose exec -T engine bfc init --tickers NVDA,AAPL,MSFT,ZION,WAL,WTFC,LLY --fdic --sweep
```

Open **`http://localhost:8000`** — zero login wall, zero cloud lock-in, 100% on your machine.

---

## Live Product Tour (Captured from [bfcap.ai](https://bfcap.ai))

### 1. Today Command Center — Morning Macro Regime, High-Conviction Ideas & Model Portfolios
<p align="center">
  <img src="docs/assets/today-command-center.png" alt="Bud Fox Capital Today Command Center" width="100%"/>
</p>

### 2. Stock Dossier — Domain-Walled Desk Heatmap, Bear Critic & Verified Receipts
<p align="center">
  <img src="docs/assets/stock-dossier.png" alt="Bud Fox Capital Stock Dossier with Bear Critic and Fact-Checked Badges" width="100%"/>
</p>

### 3. Custom Paper Portfolio Lab — 11 Illustrative Starter Templates (Plus a $0 Momentum Control)
> *Shown below are 11 illustrative portfolios running live on [bfcap.ai](https://bfcap.ai) to demonstrate different styles (Long-Only, L/S Equities, Options Spreads, Vol Arb, Biotech, Regional Banks, Crypto, Insiders & $0 Control). On `localhost`, create your own custom portfolios tailored to your exact stocks, risk budget, and strategy rules — or clone and tweak any starter template.*
<p align="center">
  <img src="docs/assets/model-portfolios.png" alt="Bud Fox Capital Custom Paper Portfolio Lab — 11 Illustrative Starter Templates" width="100%"/>
</p>

### 4. 15-Year Regime-Conditioned Historical Pattern Analog Matcher
<p align="center">
  <img src="docs/assets/regime-analogs.png" alt="Bud Fox Capital 15Y Historical Pattern Analog Matcher" width="100%"/>
</p>

---

## Architecture at a Glance

```mermaid
flowchart LR
    subgraph G1["Graph 1 · Immutable Ground Truth (TimescaleDB)"]
        D1["15Y OHLCV & Options<br/>Yahoo · FINRA · CFTC"]
        D2["Official Regulatory<br/>SEC EDGAR · FDIC Call Reports"]
        D3["Macro & Clinical<br/>FRED · ClinicalTrials.gov"]
        SNAP[("SHA-256 Evidence<br/>Snapshots")]
        D1 --> SNAP
        D2 --> SNAP
        D3 --> SNAP
    end

    subgraph WALLS["Graph 2 · Strict Desk Information Walls"]
        W1["Fundamentals &<br/>Bottoms-Up Hurdle"]
        W2["Technicals &<br/>Flow / Short Vol"]
        W3["Options / VRP /<br/>Gamma Surface"]
        W4["Sector Desks<br/>Banks · Biotech · Crypto"]
    end

    SNAP -->|"Domain-Scoped<br/>Nonce Packets"| WALLS
    WALLS -->|"Verbatim Quote<br/>Provenance Check"| BEAR["Omniscient Bear Critic<br/>(Brake-Only · Max -35%)"]
    BEAR -->|"Calibrated Consensus<br/>+ Thesis Drift Diff"| GATES["Deterministic PM Risk Gates<br/>Squeeze · Liquidity · Macro · Catalyst"]
    GATES --> PORT["Custom Paper Portfolios<br/>11 Starter Demos · $0 Control · Alpaca Paper"]
```

### How Bud Fox Capital Compares

| Capability | Typical "AI Stock Agent" Repo | Bud Fox Capital (MIT) |
|---|---|---|
| **Multi-Agent Architecture** | Shared chat history → echo chamber | **Strict Desk Information Walls** (-76% tokens) + **Brake-Only Bear Critic** |
| **Hallucination Control** | Prompt instructions ("please don't lie") | **Cryptographic Nonces + Verbatim SHA-256 Quote Verification** (98%+ pass rate) |
| **Honest Evaluation** | Cherry-picked backtests / alpha claims | **Custom Paper Test Harness (+ 11 Illustrative Demos) vs. a $0 Momentum Control** |
| **Reliability Guards** | Unbounded API spend & stale theses | **Price-Preflight Budget Gate**, **Baseline-Diff Drift**, **Transitive SEC Premise Revocation** |
| **Data Sources** | Scrape Yahoo headlines only | **15Y Prices + Full SEC EDGAR Redlines/Form 4/13F/FTDs + Official US FDIC Call Reports + FRED** |
| **LLM Lock-In** | Hardcoded OpenAI / Anthropic | **BYOK:** OpenRouter, Gemini, OpenAI, Anthropic, or **100% Local Ollama** |
| **Live Production Proof** | None | **[https://bfcap.ai](https://bfcap.ai)** (1,053 stocks live, read-only, zero login) |

---

## 100% Free Out of the Box — Upgrade with Any Paid Data Plug-In

| Layer | Included Free Out of the Box | Optional Plug-Ins (Drop Key in `.env` or Subclass `DataConnector`) |
|---|---|---|
| **Equities & Prices** | Yahoo Finance (15Y daily bars, ADV, market cap, news) | Alpaca Algo Trader Plus (live SIP ticks) |
| **Options & Vol** | Yahoo options chains + deterministic IV/skew/GEX | Alpaca OPRA live chains · Massive / Polygon · Unusual Whales |
| **Filings & Ownership** | Official SEC EDGAR (10-K/10-Q/20-F/8-K/S-3, Redline Diffs, Form 4, 13F, FTDs) | Financial Modeling Prep (FMP) earnings transcripts & Street consensus |
| **US Regional Banks** | Official US FDIC BankFind Call Reports (`api.fdic.gov` — NIM, CET1, CRE/T1, NPLs, Uninsured Dep %) | S&P Capital IQ / custom credit connectors |
| **Macro & Clinical** | FRED (15 series, free key) · CFTC COT · FINRA Short Vol · ClinicalTrials.gov | Custom macro / alt-data via `bfc/plugins/base.py` |
| **Paper Execution** | Built-in local paper ledger (Custom Portfolios + 11 Starter Demos) | Alpaca Paper API (free) · Interactive Brokers (IBKR) · Custom `PaperBrokerAdapter` |

---

## Built to Extend (YAML Desks, Data Plug-Ins & MCP)

- **Add a Custom Specialist Desk (`desks/*.yaml`):** Drop a YAML spec in [`desks/`](desks/example_saas_nrr.yaml) and run `bfc load-desks` to register a new domain-walled analyst desk with zero core code changes.
- **Plug In Third-Party Paid Data (`connectors/`):** Subclass `DataConnector` from [`bfc/plugins/base.py`](bfc/plugins/base.py) (see [`connectors/example_paid_data.py`](connectors/example_paid_data.py)) to write verifiable SHA-256 snapshots directly into Graph 1.
- **Native 16-Tool MCP Server (`bfc/mcp/server.py`):** Connect your local Bud Fox engine directly to Claude, ChatGPT, Gemini, or Cursor to query `get_stock_dossier`, `get_consensus_signals`, `get_options_chain`, `find_regime_analogs`, `scan_insider_buys`, `scan_elite_13f`, and `search_sec_filings` straight from chat.
- **Read the Deep Dive:** [`docs/Bud_Fox_Capital_Complete_Architecture.pdf`](docs/Bud_Fox_Capital_Complete_Architecture.pdf) explains the full Dual-Graph architecture for both AI engineers and investors.

---

## Contributing, Security & Disclaimer

- Contributions welcome! See [`CONTRIBUTING.md`](CONTRIBUTING.md) for how to submit custom YAML desks, data connectors, or risk-gate improvements, and [`SECURITY.md`](SECURITY.md) for responsible disclosure.
- **Research & Paper-Trading Software Only — Not Financial Advice.** Bud Fox Capital is provided strictly for educational, research, and simulated paper-trading purposes. Paper-trading URL guards (`https://paper-api.alpaca.markets`) are enforced in code by default. Nothing produced by this software constitutes investment advice or a solicitation to buy or sell any security.

Released under the **[MIT License](LICENSE)**.
