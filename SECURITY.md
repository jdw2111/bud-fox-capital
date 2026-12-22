# Security Policy

## Supported Versions

Security updates are provided on the latest `main` branch and most recent tagged release.

## Safety & Execution Boundaries

- **Paper Trading Default:** Bud Fox Capital enforces paper-trading endpoint guards (`https://paper-api.alpaca.markets`) by default. Do not remove or bypass paper-endpoint checks in shared deployments.
- **Prompt Injection Defense:** External filings, news, and market feeds are sandboxed with cryptographic per-packet nonces in `bfc/provenance.py` and verified verbatim against SHA-256 tool snapshots before scores enter consensus.
- **Never Commit Secrets:** Keep all API keys (`OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `ALPACA_API_KEY`, `FRED_API_KEY`, etc.) inside your local `.env` file (which is gitignored).

## Reporting a Vulnerability

If you discover a security vulnerability (such as prompt-injection escape, SQL injection, auth bypass in public-showcase mode, or secret leakage):

1. **Do not** open a public GitHub issue with exploit details.
2. Report it privately via GitHub's **Security Advisories** tab (`Security → Advisories → Report a vulnerability`) on `jdw2111/bud-fox-capital`.
3. Include reproduction steps and affected file paths. We will acknowledge reports promptly and coordinate a fix before public disclosure.
