<p align="center">
  <img src="bfc/web/static/brand/budfox-mark.png" width="84" alt="Bud Fox Capital Logo"/>
</p>

<h1 align="center">Bud Fox Capital</h1>

<p align="center">
  <strong>Open-Source Dual-Graph Multi-Agent Investment Research &amp; Paper-Trading Engine</strong><br/>
  Strict Desk Information Walls · 98%+ Verified Quote Provenance · Official SEC &amp; FDIC Data · Deterministic Risk Gates · 11 Automated Model Portfolios
</p>

<p align="center">
  <a href="https://bfcap.ai"><strong>Live Public Showcase (bfcap.ai) →</strong></a> &nbsp;·&nbsp;
  <a href="docs/Bud_Fox_Capital_Complete_Architecture.pdf"><strong>Architecture Whitepaper (PDF) →</strong></a> &nbsp;·&nbsp;
  <a href="AGENTS.md"><strong>AI Agent Setup (AGENTS.md) →</strong></a> &nbsp;·&nbsp;
  <a href="LICENSE"><strong>MIT License</strong></a>
</p>

---

## What Is Bud Fox Capital?

Most "AI stock tools" throw a ticker and some headlines into one giant prompt and hope the model doesn't hallucinate. **Bud Fox Capital** is built like a real multi-desk investment committee running inside a single PostgreSQL + TimescaleDB database:

- **Single-Database Dual-Graph Engine:** Graph 1 stores immutable market & regulatory truth (prices, SEC filings, FDIC Call Reports, SHA-256 evidence snapshots). Graph 2 stores per-stock AI exploration DAGs (`mandate → intent → fact → verdict`) with Cold-Graph digest folding.
- **Strict Desk Information Walls:** Each specialist desk (`technicals`, `fundamentals`, `earnings_guidance`, `options_vol`, `short_interest`, `sentiment_news`, `bank_credit_nim`, 4 Biotech desks, 3 Crypto desks) sees **only its own evidence domain** — eliminating multi-agent echo chambers, cutting prompt tokens by ~76%, and lifting verified provenance above 98%.
- **Mandatory Omniscient Adversarial Bear Critic:** The *only* desk allowed to read all domains and peer verdicts simultaneously — acting mathematically as a pure **brake pedal** (dampening conviction up to 35% when opposing, never inflating hype).
- **Anti-Hallucination Provenance & Reliability:** Cryptographic per-packet nonce sandboxing against prompt injection, deterministic verbatim quote checks against raw SHA-256 tool outputs, **Price-Preflight Budget Gating** (validating live `/api/v1/models` ceilings before sweeps start), **Baseline-Diff Re-Assessment** (`NEW / RESOLVED / REGRESSED / IMPROVED / INCOMPLETE`), and **Transitive SEC Premise Revocation** on material 8-K/S-3/10-Q/10-K filings.
- **Deterministic PM Risk Gates & 11 Competing Model Portfolios:** Short-Squeeze Gate, Macro Anti-Capitulation Guard, Options Liquidity/Spread-Economics Gate, Catalyst Guard, Risk-Budget Sizing (equalizing dollar risk across equities vs. defined-risk spreads), a **$0 Control Momentum portfolio** to scientifically measure LLM alpha, and optional **Alpaca Paper Trading** execution.

---

## 60-Second Localhost Quickstart (Let Your AI Set It Up!)

The fastest way to run Bud Fox Capital locally is to paste this repo into **Gemini / Antigravity, Codex / ChatGPT, Claude Code, or Cursor** and say:

> *"Read `AGENTS.md` and set up Bud Fox Capital on localhost for my favorite stocks (`NVDA, MSFT, ZION, WAL, LLY, ...`) using my API key."*

Or run it manually in 4 commands:

```bash
git clone https://github.com/jdw2111/bud-fox-capital.git
cd bud-fox-capital
cp .env.example .env            # Add ONE LLM key (OpenRouter, Gemini, OpenAI, Anthropic, or Ollama)
docker compose up -d --build
docker compose exec -T engine bfc migrate
docker compose exec -T engine bfc init --tickers NVDA,AAPL,MSFT,ZION,WAL,WTFC,LLY --fdic --sweep
```

Open **`http://localhost:8000`** — zero login wall, zero cloud dependencies, running 100% on your machine.

---

## Works 100% Free Out of the Box — Upgrade with Any Paid Data Plug-In

| Layer | Included Free Out of the Box | Optional Paid Plug-Ins (Drop Key in `.env` or Subclass `DataConnector`) |
|---|---|---|
| **Equities & Prices** | Yahoo Finance (15Y daily bars, ADV, market cap, news) | Alpaca Algo Trader Plus (live SIP ticks) |
| **Options & Vol** | Yahoo options chains + deterministic IV/skew | Alpaca OPRA live chains · Massive / Polygon · Unusual Whales |
| **Filings & Ownership** | Official SEC EDGAR (10-K/10-Q/20-F/8-K/S-3, Redline Diffs, Form 4, 13F, FTDs) | Financial Modeling Prep (FMP) earnings transcripts & Street consensus |
| **US Banks** | Official US FDIC BankFind Call Reports (`api.fdic.gov` — NIM, CET1, CRE/T1, NPLs, Uninsured Dep %) | S&P Capital IQ / custom credit connectors |
| **Macro & Clinical** | FRED (15 series, free key) · CFTC COT · FINRA Short Vol · ClinicalTrials.gov | Custom macro/alt-data via `bfc/plugins/base.py` |
| **Paper Execution** | Built-in local paper ledger (11 Model Portfolios + Personal Book) | Alpaca Paper API (free) · Interactive Brokers (IBKR) · Custom `PaperBrokerAdapter` |

### Extending Bud Fox Capital
- **Custom Specialist Desks (`desks/*.yaml`):** Drop a YAML file in [`desks/`](desks/example_saas_nrr.yaml) and run `bfc load-desks` to register a new sector- or industry-scoped specialist desk with zero core code changes.
- **Custom Paid Data Connectors (`connectors/`):** Implement `DataConnector` from [`bfc/plugins/base.py`](bfc/plugins/base.py) (see [`connectors/example_paid_data.py`](connectors/example_paid_data.py)).
- **Native 16-Tool MCP Server:** Connect `bfc/mcp/server.py` to your favorite AI assistant to query dossiers, consensus signals, options chains, and regime analogs directly from chat.

---

## Live Public Showcase & Architecture Whitepaper

- **Live Deployment:** Explore the hosted 1,053-stock showcase live (read-only, no sign-up) at **[https://bfcap.ai](https://bfcap.ai)**.
- **Full Technical & Plain-English Whitepaper:** Read [`docs/Bud_Fox_Capital_Complete_Architecture.pdf`](docs/Bud_Fox_Capital_Complete_Architecture.pdf).

---

## Disclaimer & License

> **Research & Paper-Trading Software Only — Not Financial Advice.** Bud Fox Capital is provided strictly for educational, research, and simulated paper-trading purposes. Nothing produced by this software constitutes investment advice or a solicitation to buy or sell any security. Paper-trading URL locks are enforced in code by default; you are solely responsible for any trading decisions.

Released under the **[MIT License](LICENSE)**.
