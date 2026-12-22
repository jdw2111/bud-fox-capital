# AGENTS.md — AI Assistant Onboarding & Localhost Setup Guide

Welcome, coding agent (Gemini / Antigravity, Codex / ChatGPT, Claude Code, Cursor, or Windsurf).
Your job is to get **Bud Fox Capital** running locally on **`http://localhost:8000`** customized to the user's exact stocks, strategies, and preferred AI model key — in under 3 minutes.

---

## Step 1 — Ask the User Three Quick Questions (Skip Any They Already Answered)

1. **LLM API Key / Provider:** Which model provider do they want to use?
   - `openrouter` *(Recommended — unlocks our 3-Lab Google Gemini 4 + DeepSeek V4 + Qwen 4 stack at ~$0.01–$0.02/stock)*
   - `gemini` (`GEMINI_API_KEY`)
   - `openai` (`OPENAI_API_KEY`)
   - `anthropic` (`ANTHROPIC_API_KEY`)
   - `ollama` (local open-weight models via `OLLAMA_BASE_URL=http://host.docker.internal:11434`)
2. **Stocks, Sectors & Portfolio Strategies of Interest:** Ask for:
   - Specific tickers (e.g., `NVDA,MSFT,AAPL,AMD,ZION,WAL,LLY,VRTX`) and/or starter packs (`sp500`, `nasdaq100`, `us_regional_banks`, `healthcare_biotech_200`, `real_economy_midcap_200`, `crypto_top_30`).
   - **Their preferred portfolio style(s):** e.g., Long-Only Quality Compounders, Concentrated Long/Short, Defined-Risk Options Spreads, Volatility Arbitrage, Regional Bank Credit, Biotech Catalysts, or Insider/13F Tracking. Bud Fox ships with **11 illustrative starter templates** (including a **$0 Momentum Control** benchmark) that users can enable, modify, or replace with their own custom portfolios directly in the UI (**Portfolio → + New Custom Model**) or via API/CLI.
3. **Optional Free/Paid Data & Paper Broker Keys:**
   - **Works 100% free out of the box** using Yahoo Finance 15Y prices, official SEC EDGAR filings/Form 4/13F/FTDs, official US FDIC Call Reports, ClinicalTrials.gov, FINRA short volume, and CFTC COT.
   - Optional upgrades if they have keys: `FRED_API_KEY` (free US macro data), `ALPACA_API_KEY` + `ALPACA_API_SECRET` (free paper trading at `https://paper-api.alpaca.markets`), `FMP_API_KEY` (earnings transcripts & Street consensus), `MASSIVE_API_KEY` (options history).

---

## Step 2 — Configure `.env` (Zero Google OAuth Needed on Localhost)

```bash
cp .env.example .env
```

Set the user's chosen LLM key (and `BFC_LLM_PROVIDER` if using `openai`, `anthropic`, `gemini`, or `ollama`) in `.env`.
Leave `GOOGLE_CLIENT_ID` and `BFC_WEB_TOKEN` empty — localhost runs automatically in single-user local mode (`http://localhost:8000`).

**Safety Invariant:** Never configure a live real-money brokerage URL. `ALPACA_BASE_URL` must always remain `https://paper-api.alpaca.markets`.

---

## Step 3 — Boot Docker & Run Migrations

```bash
docker compose up -d --build
docker compose exec -T engine bfc migrate
```

Verify health:
```bash
curl -fsS http://localhost:8000/api/health
```

---

## Step 4 — Initialize the User's Stocks & Strategy (`bfc init`)

Run the one-command onboarding wizard with the user's chosen tickers and/or packs:

```bash
# Example A: Custom watchlist of 10-30 stocks (~60-90 seconds, ~$0.25)
docker compose exec -T engine bfc init \
  --tickers NVDA,AAPL,MSFT,AMAT,ZION,WAL,WTFC,LLY,VRTX,XOM \
  --sweep

# Example B: US Regional Banks sleeve with official FDIC Call Reports
docker compose exec -T engine bfc init \
  --packs us_regional_banks \
  --fdic \
  --sweep

# Example C: Load any custom YAML specialist desks in ./desks/*.yaml
docker compose exec -T engine bfc load-desks
```

After `bfc init` finishes, tell the user to open **`http://localhost:8000`** in their browser!

---

## Step 5 — Optional: Connect the Built-In 16-Tool MCP Server

Bud Fox Capital includes a native MCP server (`bfc/mcp/server.py`) exposing 16 structured research tools (`get_stock_dossier`, `get_consensus_signals`, `get_options_chain`, `get_model_portfolios`, `find_regime_analogs`, `scan_insider_buys`, `scan_elite_13f`, `search_sec_filings`, etc.) so the user can query their local Bud Fox engine directly from ChatGPT, Claude, Gemini, or Cursor.

---

## Extending Bud Fox Capital (Paid Data, Custom Desks & Brokers)

- **Add a Custom Specialist Desk:** Drop a YAML file into `./desks/` (see `desks/example_saas_nrr.yaml`) and run `docker compose exec -T engine bfc load-desks`.
- **Plug In Third-Party Paid Data:** Subclass `DataConnector` from `bfc/plugins/base.py` (see `connectors/example_paid_data.py`) to write verified snapshots directly into Graph 1 (`evidence_snapshots`) and expose them to any specialist desk's strict evidence wall.
- **Add a Broker Adapter:** Subclass `PaperBrokerAdapter` in `bfc/plugins/base.py` (defaulting strictly to paper trading endpoints).

---

## Running Tests

```bash
pytest -q
```
