# Contributing to Bud Fox Capital

Thank you for your interest in contributing to **Bud Fox Capital**!

We love contributions across four main areas:
1. **New Specialist Desks (`desks/*.yaml`)** — Sector- or industry-specific analyst desks (e.g., SaaS NRR & RPO, Semiconductors & CapEx Cycles, REITs/FFO, Energy & Crack Spreads, Insurance Combined Ratios).
2. **Data Connectors (`connectors/`)** — Free or optional paid data plug-ins subclassing `DataConnector` from [`bfc/plugins/base.py`](bfc/plugins/base.py) that write clean, SHA-256 verifiable snapshots into Graph 1 (`evidence_snapshots`).
3. **Broker / Execution Adapters** — Paper-trading broker integrations subclassing `PaperBrokerAdapter` from [`bfc/plugins/base.py`](bfc/plugins/base.py).
4. **Core Engine, Risk Gates & UI Improvements** — Deterministic risk gates, provenance verification, portfolio analytics, and terminal UX.

---

## Core Architectural Invariants (Please Keep These Intact)

Before opening a PR, please ensure your change respects these four rules:

1. **Strict Desk Information Walls:** Specialist desks must declare a tight, domain-specific `evidence_sources` allowlist. Only `bear_critic` is allowed omniscient cross-desk visibility.
2. **Verifiable Provenance:** Any new data connector must return structured JSON/text snapshots that can be hashed and checked verbatim by `bfc/provenance.py`.
3. **Paper-Trading Safety Only (Strict Policy):** Never hardcode, default to, or enable live real-money brokerage URLs. **PRs that add live-money order routing, bypass `validate_paper_alpaca_url()`, or weaken paper-trading safety locks will be closed without review.** All broker adapters must strictly target paper/sandbox endpoints.
4. **Zero Mandatory Paid Paywalls:** Core features must continue to work 100% free out of the box (Yahoo Finance, SEC EDGAR, FDIC BankFind, FRED, ClinicalTrials.gov, FINRA, CFTC). Paid connectors must always degrade gracefully when their API key is absent.

---

## AI-Assisted Pull Request Policy

Bud Fox Capital is an AI-native project and we welcome well-crafted PRs written with coding assistants (Claude Code, Codex, Gemini, Cursor, etc.) — **provided a human stands behind every line**:

- **Disclose AI assistance** in the PR description.
- **Keep PRs focused and small** — one new YAML desk, one connector, or one bug fix per PR. Massive multi-thousand-line drive-by PRs will be closed.
- **Run tests locally** (`pytest -q`) and verify your change actually works before opening the PR.
- **Understand what you submit** — contributors must be able to explain architectural tradeoffs and respond to review feedback. Low-effort, unreviewed "AI slop" PRs will be closed immediately.

---

## Local Development Workflow

```bash
# 1. Clone and install in editable mode
git clone https://github.com/jdw2111/bud-fox-capital.git
cd bud-fox-capital
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]" pytest

# 2. Run the full unit test suite (190+ tests, runs offline in <1s)
pytest -q
```

### Submitting a Pull Request
1. Fork the repository and create a descriptive branch (`feat/reit-ffo-desk`, `fix/edgar-rate-limit`).
2. Add unit tests under `tests/` covering your new desk, connector, or logic.
3. Run `pytest -q` and ensure all tests pass with zero warnings or regressions.
4. Open a Pull Request describing the investment/engineering rationale and how you verified it.

---

## Code of Conduct & Disclaimer

Be respectful, evidence-driven, and constructive. Remember that Bud Fox Capital is open-source **research and paper-trading software** — never submit PRs promising guaranteed returns or financial advice.
