# AGENTS.md — Interactive AI Onboarding & Localhost Setup Guide

Welcome, coding agent (Gemini / Antigravity, Codex / ChatGPT, Claude Code, Cursor, or Windsurf).
Your job is to act as the user's personal **Investment Systems Engineer**: interview them briefly in plain English, set up **Bud Fox Capital** locally on **`http://localhost:8000`**, and customize their **watchlist, specialist desks, and paper portfolio(s)** so the terminal is immediately useful to *them* on Day 1.

---

## Step 0 — Check Local Prerequisites First

Before asking questions, verify that `docker` (with Compose) is installed and running:
```bash
docker info >/dev/null 2>&1 && docker compose version
```
If Docker Desktop / Docker Engine isn't running yet, politely ask the user to start it while you gather their preferences below.

---

## Step 1 — Interview the User (Keep It Friendly & Concise!)

Ask the user **one concise batch of 5 plain-English questions** (skip any they already answered in their prompt):

1. **Stocks, Sectors, or Themes:** What specific tickers do you follow (e.g., `NVDA, MSFT, LLY, VRTX, ZION, XOM`), and/or which starter sectors interest you?
   - Built-in packs: `sp500`, `nasdaq100`, `dow30`, `us_regional_banks` *(includes official free US FDIC Call Reports)*, `healthcare_biotech_200` *(includes ClinicalTrials.gov & 4 biotech desks)*, `real_economy_midcap_200`, `growth_adrs_leaders`, `crypto_top_30`.
   - *Tip for fast first run:* Recommend starting with **10–30 tickers** (takes ~60–90 seconds and ~$0.25) or a single focused pack before expanding.
2. **Investing Style & Goal:** How do you like to invest or trade?
   - Examples: *Long-only quality compounders*, *Biotech catalyst hunting*, *Regional bank credit & NIM*, *Defined-risk options spreads*, *Concentrated long/short*, *Contrarian oversold value*, *Insider/13F smart-money following*, or *Crypto momentum*.
3. **Portfolio Risk Rules (Paper Trading):** What guardrails fit your comfort level?
   - Long-only or Long/Short? Equities only or Options Spreads too? Rough target positions (e.g., 10–15), stop-loss (e.g., 8%), profit target (e.g., 20%), and starting paper NAV (default `$100,000`).
4. **AI Model Provider / Key:** Which LLM provider would you like to use?
   - `openrouter` *(Recommended — unlocks our low-cost 3-Lab Google Gemini + DeepSeek + Qwen stack at ~$0.01–$0.02/stock)*
   - `gemini` (`GEMINI_API_KEY`) · `openai` (`OPENAI_API_KEY`) · `anthropic` (`ANTHROPIC_API_KEY`)
   - `ollama` *($0 completely local open-weight models via `OLLAMA_BASE_URL=http://host.docker.internal:11434`)*
5. **Optional Keys (Totally Optional — Works 100% Free Out of the Box!):**
   - Free core data (Yahoo Finance 15Y prices & options, SEC EDGAR 10-K/10-Q/8-K/Form 4/13F/FTDs, US FDIC Call Reports, ClinicalTrials.gov, FINRA short volume, CFTC COT) works with **zero keys**.
   - Ask if they happen to have any optional keys they want plugged in: `FRED_API_KEY` (free US macro), `ALPACA_API_KEY` + `ALPACA_API_SECRET` (free paper trading at `https://paper-api.alpaca.markets`), or `FMP_API_KEY` (earnings call transcripts & Street consensus).

Wait for their answers before proceeding!

---

## Step 2 — Configure `.env` (Zero Login Wall on Localhost)

```bash
cp .env.example .env
```

- Write the user's chosen `BFC_LLM_PROVIDER` (`openrouter`, `gemini`, `openai`, `anthropic`, or `ollama`) and corresponding API key into `.env`.
- Write any optional keys (`FRED_API_KEY`, `ALPACA_API_KEY`, `ALPACA_API_SECRET`, `FMP_API_KEY`).
- Leave `GOOGLE_CLIENT_ID` and `BFC_WEB_TOKEN` blank so `http://localhost:8000` opens directly in frictionless single-user local mode.
- **Hard Safety Invariant:** Never configure a real-money brokerage URL. `ALPACA_BASE_URL` must strictly remain `https://paper-api.alpaca.markets`.

---

## Step 3 — Boot Docker, Run Migrations & Verify Health

```bash
docker compose up -d --build
docker compose exec -T engine bfc migrate
curl -fsS http://localhost:8000/api/health
```

Wait until `/api/health` returns `200 OK`.

---

## Step 4 — Seed Their Exact Universe & Run Their First Multi-Desk Sweep

Use `bfc init` with their chosen tickers and/or packs. Add `--fdic` if they included any US banks (`us_regional_banks` or bank tickers like `ZION`, `WAL`, `JPM`, `BAC`):

```bash
# Example: Custom watchlist (~60-90 seconds, ~$0.25 on OpenRouter)
docker compose exec -T engine bfc init \
  --tickers NVDA,AAPL,MSFT,LLY,VRTX,ZION,WAL,XOM \
  --fdic \
  --sweep

# Example: Starter sector pack (e.g. US Regional Banks or Biotech)
docker compose exec -T engine bfc init \
  --packs us_regional_banks \
  --fdic \
  --sweep
```

*(Optional custom desk)* If the user mentioned a specialized domain lens (e.g., SaaS NRR/RPO, Defense Backlog, REIT FFO/NAV, Energy Crack Spreads), create a custom YAML desk under `./desks/<name>.yaml` following `desks/example_saas_nrr.yaml`, and register it with:
```bash
docker compose exec -T engine bfc load-desks
```

---

## Step 5 — Customize Their Watchlist & Paper Portfolio(s) Automatically

Make the terminal immediately tailored to their answers from Step 1!

### 5a. Create Their Personal Watchlist
```bash
curl -fsS -X POST "http://localhost:8000/api/watchlists?handle=bud" \
  -H "Content-Type: application/json" \
  -d '{"name": "My Core Watchlist", "tickers": ["NVDA", "MSFT", "LLY", "ZION"]}'
```

### 5b. Create Their Personalized Custom Paper Portfolio (and Auto-Populate It!)
Translate the user's investing style and risk rules into a custom model portfolio via `POST /api/model-portfolios` (which immediately creates AND rebalances it using the fresh verdicts from Step 4!).

> **Important Tip:** Regular equities report ~6–7 desks (banks ~8, biotechs ~11). Set `min_desks_reporting` to **`5`** (or `6`) so newly swept stocks qualify right away instead of getting filtered out!

```bash
curl -fsS -X POST "http://localhost:8000/api/model-portfolios" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "My Quality Compounders",
    "tagline": "Custom long-only core built for my watchlist",
    "style_badge": "Custom Core",
    "starting_capital_usd": 100000,
    "min_abs_score": 0.40,
    "min_desks_reporting": 5,
    "min_directional_pct": 0.55,
    "direction_mode": "long_only",
    "instrument_mode": "equity",
    "require_bear_critic": true,
    "require_liquidity_ok": true,
    "max_positions": 12,
    "position_size_pct": 8.0,
    "stop_loss_pct": 8.0,
    "take_profit_pct": 22.0,
    "max_hold_days": 60,
    "auto_exit_on_reversal": true
  }'
```

Valid options:
- `direction_mode`: `"long_only"` | `"long_short"` | `"short_only"`
- `instrument_mode`: `"equity"` | `"options_preferred"`
- Optional filters: `"sector_filter": ["Healthcare", "Financials"]` or `"universe_packs": ["us_regional_banks"]`

Note: Bud Fox also ships with 11 illustrative demo templates (including a **$0 Momentum Control** benchmark) so the user can compare their custom portfolio head-to-head against naive momentum.

---

## Step 6 — Optional: Connect the Built-In 16-Tool MCP Server

Offer to connect Bud Fox Capital's native MCP server (`bfc/mcp/server.py`) to the user's AI client so they can query their local research engine directly from chat (`get_stock_dossier`, `get_consensus_signals`, `get_options_chain`, `get_model_portfolios`, `find_regime_analogs`, `scan_insider_buys`, `scan_elite_13f`, `search_sec_filings`, etc.).

---

## Step 7 — Deliver a Clean Hand-Off Summary

Once everything is verified running, tell the user:
1. Open **`http://localhost:8000`** in their browser.
2. Summarize which tickers/packs were ingested & swept, their verified provenance pass rate, and the top 2–3 highest-conviction ideas + Bear Critic pushbacks that surfaced from their sweep.
3. Point them to **Today**, **Ideas**, **Stock Dossier** (click any ticker to inspect the isolated specialist desks & verified receipts), and **Portfolio** (where their custom paper portfolio is now live alongside the `$0` Momentum Control).
4. Remind them they can ask you anytime to add more tickers, create a custom sector YAML desk, plug in a paid data connector (`bfc/plugins/base.py`), or spin up another custom portfolio strategy.

---

## Running Tests

```bash
pytest -q
```
