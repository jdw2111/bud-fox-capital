"""Unified CLI for Bud Fox Capital (`bfc`)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import click

from bfc.agents.runtime import EngineRuntime
from bfc.config import load_settings
from bfc.db import Database
from bfc.ingest.clinicaltrials import ClinicalTrialsIngestor
from bfc.ingest.crypto_free import CryptoFreeIngestor
from bfc.ingest.edgar import EdgarIngestor
from bfc.ingest.enrichment_free import FreeEnrichmentIngestor
from bfc.ingest.fred import FredIngestor
from bfc.ingest.funds_13f import Funds13FIngestor
from bfc.ingest.relations import GraphRelationsBuilder
from bfc.ingest.sec_warehouse import SecWarehouseIngestor
from bfc.ingest.universe import (
    CRYPTO_TOP_30,
    GROWTH_ADRS_LEADERS,
    MACRO_CREDIT_ETFS,
    STARTER_BIOTECH_NAMES,
    fetch_fmp_index_constituents,
    fetch_public_big_three,
    load_pack_from_csv,
    upsert_universe_entries,
)
from bfc.ingest.yahoo_free import YahooFreeIngestor
from bfc.ops.telegram_bot import TelegramApprovalBot
from bfc.screener.tier1 import Tier1Screener

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# Never leak query-string API keys (FMP/FRED) into stdout or cron logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


@click.group()
def main() -> None:
    """Bud Fox Capital — Multi-Agent Investment Research & Dual-Graph Engine CLI."""


@main.command("ingest-universe")
@click.option("--public", is_flag=True, help="Fetch free public S&P 500, NASDAQ-100 & Dow 30 constituent tables.")
@click.option("--fmp", is_flag=True, help="Fetch live S&P 500, NASDAQ-100, Dow 30 & XBI/IBB from FMP API.")
@click.option("--csv", "csv_path", type=click.Path(exists=True, path_type=Path), help="Import tickers from CSV.")
@click.option("--pack", default="sp500", help="Target universe pack code when using --csv.")
def ingest_universe(public: bool, fmp: bool, csv_path: Path | None, pack: str) -> None:
    """Loads deduplicated universe packs into the Security Master Graph."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        total = upsert_universe_entries(db, MACRO_CREDIT_ETFS + STARTER_BIOTECH_NAMES)
        click.echo(f"Upserted {total} built-in macro/credit ETFs & starter biotech names.")
        if public:
            entries = fetch_public_big_three()
            n = upsert_universe_entries(db, entries)
            click.echo(f"Upserted {n} public Big-Three (S&P 500 + NASDAQ-100 + Dow 30) memberships.")
        if fmp:
            entries = fetch_fmp_index_constituents(settings)
            n = upsert_universe_entries(db, entries)
            click.echo(f"Upserted {n} FMP index & biotech pack memberships.")
        if csv_path:
            entries = load_pack_from_csv(csv_path, pack)
            n = upsert_universe_entries(db, entries)
            click.echo(f"Upserted {n} rows from {csv_path} into pack '{pack}'.")
    finally:
        db.close()


@main.command("ingest-expansion")
def ingest_expansion() -> None:
    """Loads the High-Beta Growth/ADR/Crypto-Equities pack and Crypto Top 30 pack into Security Master."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        n_eq = upsert_universe_entries(db, GROWTH_ADRS_LEADERS)
        n_cr = upsert_universe_entries(db, CRYPTO_TOP_30)
        click.echo(f"Upserted {n_eq} Growth/ADR/Crypto-Equity names + {n_cr} Crypto Top 30 tokens.")
    finally:
        db.close()


@main.command("ingest-crypto")
@click.option("--period", default="5y", help="yfinance history period for 24/7 crypto spot OHLCV (e.g. 3mo, 1y, 5y).")
def ingest_crypto(period: str) -> None:
    """Backfills FREE 24/7 crypto spot bars + Hyperliquid perps, CoinGecko tokenomics, DeFiLlama TVL/M2 & Deribit vol."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        ing = CryptoFreeIngestor(db)
        bars_res = ing.backfill_spot_bars(period=period)
        click.echo(f"Crypto spot OHLCV ({period}): {bars_res}")
        intel_res = ing.ingest_crypto_intelligence()
        click.echo(f"Crypto intelligence snapshots: {intel_res}")
    finally:
        db.close()


@main.command("ingest-free")
@click.option("--edgar-limit", default=25, help="Max companies to sync XBRL cash/burn/S-3 filings per run.")
@click.option("--trials-limit", default=25, help="Max healthcare/biotech companies to query on ClinicalTrials.gov.")
def ingest_free(edgar_limit: int, trials_limit: int) -> None:
    """Runs FREE public data ingestors: SEC EDGAR, FRED macro/credit OAS, and ClinicalTrials.gov v2."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        # 1. FRED macro & credit spreads
        if settings.fred_api_key:
            snap_id, data = FredIngestor(settings, db).fetch_macro_credit_snapshot()
            click.echo(f"FRED macro/credit snapshot saved ({snap_id}) covering {len(data)} series.")
        else:
            click.echo("Skipping FRED (FRED_API_KEY not set).")

        # 2. SEC EDGAR CIK sync + XBRL cash runway / revenue / debt / S-3 shelves
        edgar = EdgarIngestor(settings, db)
        ciks = edgar.sync_ciks()
        click.echo(f"SEC EDGAR synced {ciks} company CIKs.")
        if edgar_limit > 0:
            with db.connection() as conn:
                edgar_targets = conn.execute(
                    """
                    SELECT c.id, c.ticker, c.cik
                    FROM companies c
                    LEFT JOIN LATERAL (
                        SELECT max(as_of_ts) AS last_edgar
                        FROM evidence_snapshots es
                        WHERE es.company_id = c.id AND es.source_vendor = 'edgar'
                    ) e ON true
                    WHERE c.is_active AND NOT c.is_etf AND c.cik IS NOT NULL
                    ORDER BY (e.last_edgar IS NULL) DESC, e.last_edgar ASC NULLS FIRST,
                             c.is_clinical_stage DESC, c.id ASC
                    LIMIT %s
                    """,
                    (edgar_limit,),
                ).fetchall()
            edgar_ok, edgar_err = 0, 0
            for idx, row in enumerate(edgar_targets, 1):
                try:
                    edgar.ingest_company_fundamentals_and_filings(row["id"], row["ticker"], row["cik"])
                    edgar_ok += 1
                    if idx % 50 == 0 or idx == len(edgar_targets):
                        click.echo(f"  EDGAR progress: {idx}/{len(edgar_targets)} (ok={edgar_ok}, err={edgar_err})")
                except Exception as exc:  # noqa: BLE001
                    edgar_err += 1
                    logging.getLogger("bfc.cli").warning("EDGAR skip %s: %s", row["ticker"], exc)

        # 3. ClinicalTrials.gov v2 (Healthcare / Biotechnology only!)
        if trials_limit > 0:
            ct = ClinicalTrialsIngestor(db)
            with db.connection() as conn:
                bio_targets = conn.execute(
                    """
                    SELECT c.id, c.ticker, c.name
                    FROM companies c
                    LEFT JOIN LATERAL (
                        SELECT max(as_of_ts) AS last_ct
                        FROM evidence_snapshots es
                        WHERE es.company_id = c.id AND es.source_vendor = 'clinicaltrials'
                    ) t ON true
                    WHERE c.is_active AND NOT c.is_etf
                      AND c.sector IN ('Healthcare','Biotechnology')
                    ORDER BY (t.last_ct IS NULL) DESC, t.last_ct ASC NULLS FIRST,
                             c.is_clinical_stage DESC, c.id ASC
                    LIMIT %s
                    """,
                    (trials_limit,),
                ).fetchall()
            ct_ok, ct_trials, ct_err = 0, 0, 0
            for idx, row in enumerate(bio_targets, 1):
                try:
                    n = ct.ingest_company_trials(row["id"], row["ticker"], row["name"])
                    ct_ok += 1
                    ct_trials += n
                    if idx % 25 == 0 or idx == len(bio_targets):
                        click.echo(
                            f"  ClinicalTrials progress: {idx}/{len(bio_targets)} "
                            f"(ok={ct_ok}, trials={ct_trials}, err={ct_err})"
                        )
                except Exception as exc:  # noqa: BLE001
                    ct_err += 1
                    logging.getLogger("bfc.cli").warning("ClinicalTrials skip %s: %s", row["ticker"], exc)
    finally:
        db.close()


@main.command("ingest-market-free")
@click.option("--bars-limit", default=750, help="Max symbols to backfill daily OHLCV + 20D ADV.")
@click.option("--period", default="3mo", help="yfinance history period (e.g. 3mo, 1y, 5y, 10y).")
@click.option("--options-limit", default=30, help="Max top-ADV symbols to snapshot live options chains.")
def ingest_market_free(bars_limit: int, period: str, options_limit: int) -> None:
    """Backfills FREE daily OHLCV bars, 20D ADV, market caps & live options chains via yfinance."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        ing = YahooFreeIngestor(db)
        if bars_limit > 0:
            b = ing.backfill_daily_bars_and_adv(limit=bars_limit, period=period)
            click.echo(f"Backfilled {b['bars']} daily OHLCV bars ({period}) & 20D ADV across {b['tickers']} symbols.")
        if options_limit > 0:
            o = ing.snapshot_options_chains(limit=options_limit)
            click.echo(f"Captured {o['contracts']} live option contracts across {o['tickers']} symbols.")
    finally:
        db.close()


@main.command("ingest-enrichment")
@click.option("--limit", default=100, help="Max non-ETF companies to enrich with short interest, estimates, earnings & news.")
def ingest_enrichment(limit: int) -> None:
    """Enriches companies with FREE short interest, analyst estimates, earnings dates & news headlines."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = FreeEnrichmentIngestor(db).enrich_companies(limit=limit)
        click.echo(f"Free enrichment complete: {res}")
    finally:
        db.close()


@main.command("ingest-sec-financials")
@click.option("--limit", default=700, help="Max companies to backfill 5+ years of quarterly GAAP financials.")
@click.option("--years", default=6, help="Years of quarterly/annual history to ingest.")
def ingest_sec_financials(limit: int, years: int) -> None:
    """Backfills 5+ years of quarterly & annual GAAP financial statements from SEC XBRL ($0)."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = SecWarehouseIngestor(settings, db).backfill_quarterly_financials(limit=limit, years=years)
        click.echo(f"SEC quarterly financials complete: {res}")
    finally:
        db.close()


@main.command("ingest-sec-corpus")
@click.option("--limit", default=700, help="Max companies to download full-text 10-K/10-Q/8-K/S-3 & parse Form 4 XML.")
@click.option("--max-10k", default=10, show_default=True, help="Latest 10-K filings per company (10 = 10 years).")
@click.option("--max-10q", default=30, show_default=True, help="Latest 10-Q filings per company (30 = 10 years).")
@click.option("--max-8k", default=3, show_default=True, help="Latest 8-K filings per company.")
@click.option("--max-dilution", default=3, show_default=True, help="Latest S-3/424B5/S-1 dilution filings per company.")
@click.option("--max-form4", default=5, show_default=True, help="Latest Form 4 XML filings per company.")
def ingest_sec_corpus(
    limit: int,
    max_10k: int,
    max_10q: int,
    max_8k: int,
    max_dilution: int,
    max_form4: int,
) -> None:
    """Downloads full-text SEC 10-K/10-Q/8-K/S-3/424B5 corpus + parses Form 4 insider buy/sell XML ($0)."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = SecWarehouseIngestor(settings, db).backfill_fulltext_filings_and_form4(
            limit=limit,
            max_10k=max_10k,
            max_10q=max_10q,
            max_8k=max_8k,
            max_dilution=max_dilution,
            max_form4=max_form4,
        )
        click.echo(f"SEC full-text corpus & Form 4 complete: {res}")
    finally:
        db.close()


@main.command("ingest-13f")
@click.option("--quarters", default=2, help="Recent 13F-HR quarters per elite fund.")
def ingest_13f(quarters: int) -> None:
    """Ingests quarterly 13F-HR holdings of elite biotech & institutional funds from SEC EDGAR ($0)."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = Funds13FIngestor(settings, db).ingest_elite_funds(quarters_per_fund=quarters)
        click.echo(f"Elite 13F smart-money sync complete: {res}")
    finally:
        db.close()


@main.command("build-relations")
@click.option("--min-corr", default=0.45, type=float, help="Min 5Y return correlation for statistical peer edges.")
@click.option("--top-k", default=5, type=int, help="Max correlated peers per company.")
def build_relations(min_corr: float, top_k: int) -> None:
    """Builds Security Master Graph edges (sector ETFs, credit proxies, competitors, 5Y correlation peers)."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = GraphRelationsBuilder(db).build_all(min_corr=min_corr, top_k_peers=top_k)
        click.echo(f"Security Master relations built: {res}")
    finally:
        db.close()


@main.command("screen")
def run_screen() -> None:
    """Runs the Tier-1 deterministic screener ($0 LLM) and spawns Tier-2 explorations."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        screener = Tier1Screener(settings, db)
        candidates = screener.scan_candidates()
        for c in candidates:
            click.echo(f"  [{c.pack_bucket}] {c.ticker} (score={c.score}): {'; '.join(c.reasons[:2])}")
        exps = screener.spawn_triggered_explorations(candidates)
        click.echo(f"Spawned {len(exps)} new Tier-2 explorations: {exps}")
    finally:
        db.close()


@main.command("run-engine")
@click.option("--once", is_flag=True, help="Run a single Planner -> Workers -> Consensus cycle and exit.")
@click.option("--poll", default=15, help="Poll interval in seconds when running continuously.")
@click.option("--workers", default=8, help="Concurrent specialist desk worker threads.")
def run_engine(once: bool, poll: int, workers: int) -> None:
    """Starts the Tier-2/Tier-3 Multi-Agent Planner, Specialist Workers & Consensus loop."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        rt = EngineRuntime(settings, db, max_workers=workers)
        if once:
            stats = rt.run_one_cycle()
            click.echo(f"Cycle stats: {stats}")
        else:
            rt.run_forever(poll_interval_sec=poll)
    finally:
        db.close()


@main.command("evaluate-consensus")
def evaluate_consensus_cmd() -> None:
    """Runs Tier-3 consensus evaluation and enqueues human-in-the-loop trade approvals."""
    from bfc.agents.consensus import ConsensusEvaluator

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        ids = ConsensusEvaluator(db).evaluate_and_enqueue_approvals()
        click.echo(f"Enqueued {len(ids)} trade approval(s): {ids}")
    finally:
        db.close()


@main.command("rebalance-models")
@click.option("--code", default="", help="Optional single model portfolio code to rebalance (blank = all active).")
def rebalance_models_cmd(code: str) -> None:
    """Marks to market, processes auto-exits, and auto-trades all active Model Paper Portfolios."""
    from bfc.ops.model_portfolios import rebalance_all_model_portfolios

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = rebalance_all_model_portfolios(db, portfolio_code=code.strip() or None)
        click.echo(f"Model portfolios rebalanced: {res}")
    finally:
        db.close()


@main.command("invalidate-post-catalyst")
@click.option("--lookback-days", default=7, help="Look back N days for passed Earnings/Clinical Readouts.")
@click.option("--no-rescreen", is_flag=True, help="Expire stale verdicts without spawning fresh Tier-2 explorations.")
def invalidate_post_catalyst_cmd(lookback_days: int, no_rescreen: bool) -> None:
    """Expires stale pre-earnings / pre-clinical verdicts and scores post-catalyst drift."""
    from bfc.ops.analytics import run_post_catalyst_invalidation

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = run_post_catalyst_invalidation(
            db, settings, lookback_days=lookback_days, trigger_rescreen=not no_rescreen
        )
        click.echo(f"Post-catalyst invalidation complete: {res}")
    finally:
        db.close()


@main.command("ibkr-status")
def ibkr_status_cmd() -> None:
    """Checks Interactive Brokers (IB Gateway) connectivity, account NAV, and safety guardrails."""
    from bfc.ops.ibkr import IBKRBridge

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = IBKRBridge(settings).get_status_and_account(db)
        click.echo(res)
    finally:
        db.close()


@main.command("mcp-stdio")
@click.option("--handle", default="bud", help="Active Bud Fox user handle to scope read-only queries.")
@click.option("--no-portfolio", is_flag=True, help="Hide model portfolio & Alpaca balances (research-only mode).")
def mcp_stdio_cmd(handle: str, no_portfolio: bool) -> None:
    """Starts the strict read-only MCP JSON-RPC stdio server (for SSH tunneling; zero HTTP exposure)."""
    import sys
    from bfc.mcp.server import BudFoxReadOnlyMCP

    # Ensure ALL logs go strictly to stderr so stdout carries pure JSON-RPC frames
    for h in list(logging.root.handlers):
        logging.root.removeHandler(h)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            u = conn.execute(
                "SELECT id, is_active FROM users WHERE handle = %s",
                (handle.strip().lower(),),
            ).fetchone()
        if not u or not u["is_active"]:
            sys.stderr.write(f"Denied: user handle '{handle}' is unknown or inactive.\n")
            sys.exit(2)

        srv = BudFoxReadOnlyMCP(
            settings,
            db,
            user_handle=handle,
            allow_portfolio_read=not no_portfolio,
        )
        srv.serve_stdio()
    finally:
        db.close()


@main.command("sweep-universe")
@click.option("--limit", default=0, help="Max companies to sweep (0 = all).")
@click.option("--batch-size", default=12, help="Companies processed per live-streaming batch.")
@click.option("--workers", default=16, help="Concurrent specialist desk worker threads.")
@click.option("--min-desks", default=6, help="Skip companies that already have >= this many fresh desk verdicts.")
@click.option("--tickers", default="", help="Optional comma-separated tickers to sweep directly (e.g. BTC,ETH,SOL).")
@click.option("--refresh-all", is_flag=True, help="Refresh ALL active non-ETF symbols batch-by-batch (expiring only active batch).")
@click.option("--opus-top-n", default=150, show_default=True, help="Top-N most liquid names routed to Gemini 4 Carbon & DeepSeek V4 Pro on priority desks.")
def sweep_universe_cmd(
    limit: int,
    batch_size: int,
    workers: int,
    min_desks: int,
    tickers: str,
    refresh_all: bool,
    opus_top_n: int,
) -> None:
    """Runs a resumable full-universe or tri-lab full-refresh multi-desk sweep."""
    from bfc.ops.sweeper import UniverseSweeper

    settings = load_settings()
    db = Database.from_settings(settings, max_size=max(24, workers + 8))
    try:
        sweeper = UniverseSweeper(
            settings,
            db,
            workers=workers,
            batch_size=batch_size,
            min_desks=min_desks,
        )
        ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()] if tickers else None
        summary = sweeper.run(limit=limit, tickers=ticker_list, refresh_all=refresh_all, opus_top_n=opus_top_n)
        click.echo(f"Universe sweep summary: {summary}")
    finally:
        db.close()


@main.command("consensus")
@click.option("--handle", default="bud", help="User handle from `users` table.")
def show_consensus(handle: str) -> None:
    """Displays personalized SQL consensus rankings for a given user profile."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            rows = conn.execute(
                """
                SELECT s.ticker, s.sector, s.bullish_desks, s.bearish_desks,
                       s.desks_reporting, s.consensus_score, s.qualifies_for_structuring
                FROM v_user_consensus_signals s
                JOIN users u ON u.id = s.user_id
                WHERE u.handle = %s
                ORDER BY ABS(s.consensus_score) DESC
                LIMIT 25
                """,
                (handle,),
            ).fetchall()
        if not rows:
            click.echo(f"No fresh consensus signals yet for @{handle}.")
            return
        for r in rows:
            flag = "QUALIFIES" if r["qualifies_for_structuring"] else "watch"
            click.echo(
                f"{r['ticker']:<6} {r['sector']:<18} score={r['consensus_score']:>7}  "
                f"({r['bullish_desks']}B/{r['bearish_desks']}S of {r['desks_reporting']})  [{flag}]"
            )
    finally:
        db.close()


@main.command("send-digest")
@click.option("--handle", default="", help="Send to one user handle (blank = all active users with emails).")
@click.option("--session", default="Pre-Market Briefing", help="Email session (Pre-Market Briefing | Post-Close Recap | Weekly Executive Review).")
@click.option("--only-et-hour", type=int, default=None, help="DST-safe guard: only send if current US Eastern hour matches (0-23).")
def send_digest_cmd(handle: str, session: str, only_et_hour: int | None) -> None:
    """Sends personalized session-aware HTML executive briefing emails via Resend."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from bfc.ops.email_digest import send_digest_via_resend

    if only_et_hour is not None:
        now_et = datetime.now(ZoneInfo("America/New_York"))
        if now_et.hour != only_et_hour:
            click.echo(f"Skipping {session}: current ET hour is {now_et.hour:02d}, expected {only_et_hour:02d}.")
            return

    settings = load_settings()
    db = Database.from_settings(settings)
    app_db = Database.from_settings(settings, use_app_role=True)
    try:
        res = send_digest_via_resend(
            settings,
            db,
            handle=handle.strip() or None,
            session_label=session,
            app_db=app_db,
        )
        click.echo(f"Sent {len(res)} briefing email(s): {res}")
    finally:
        app_db.close()
        db.close()


@main.command("telegram-bot")
def run_telegram_bot() -> None:
    """Starts the per-user Telegram Trade Approval & Peer Feed bot."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        TelegramApprovalBot(settings, db).poll_forever()
    finally:
        db.close()


@main.group("invite")
def invite_group() -> None:
    """Manage the invite-only Google Sign-In allowlist."""


@invite_group.command("add")
@click.argument("email")
@click.option("--role", type=click.Choice(["admin", "member"]), default="member", help="User role.")
@click.option("--handle", default="", help="Optional existing handle to bind (e.g. founder or biotech_partner).")
@click.option("--packs", default="sp500,nasdaq100,dow30", help="Comma-separated default universe packs.")
@click.option("--note", default="", help="Optional invite note.")
def invite_add(email: str, role: str, handle: str, packs: str, note: str) -> None:
    """Adds or updates an invited Google email on the allowlist."""
    norm = email.strip().lower()
    pack_list = [p.strip() for p in packs.split(",") if p.strip()] or ["sp500", "nasdaq100", "dow30"]
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            conn.execute(
                """
                INSERT INTO invited_emails (email, role, default_handle, default_packs, note)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (email) DO UPDATE
                SET role = EXCLUDED.role,
                    default_handle = EXCLUDED.default_handle,
                    default_packs = EXCLUDED.default_packs,
                    note = EXCLUDED.note
                """,
                (norm, role, handle.strip().lower() or None, pack_list, note.strip()),
            )
            conn.commit()
        click.echo(f"Invited {norm} (role={role}, handle={handle or 'auto'}, packs={pack_list})")
    finally:
        db.close()


@invite_group.command("list")
def invite_list() -> None:
    """Lists all invited Google emails and acceptance status."""
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            rows = conn.execute(
                """
                SELECT email, role, default_handle, default_packs, accepted_at, note
                FROM invited_emails
                ORDER BY created_at DESC
                """
            ).fetchall()
        if not rows:
            click.echo("Invite list is empty. Add one with: bfc invite add you@gmail.com --role admin --handle founder")
            return
        for r in rows:
            status = "ACCEPTED" if r["accepted_at"] else "pending"
            click.echo(
                f"{r['email']:<34} role={r['role']:<6} handle={r['default_handle'] or '-':<16} [{status}] {r['note']}"
            )
    finally:
        db.close()


@invite_group.command("remove")
@click.argument("email")
def invite_remove(email: str) -> None:
    """Revokes an email from the invite allowlist."""
    norm = email.strip().lower()
    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            res = conn.execute("DELETE FROM invited_emails WHERE email = %s RETURNING email", (norm,)).fetchone()
            conn.commit()
        if res:
            click.echo(f"Removed {norm} from invite list.")
        else:
            click.echo(f"{norm} was not on the invite list.")
    finally:
        db.close()


@main.command("calibrate-desks")
@click.option("--lookback-days", default=180, show_default=True, help="Trailing lookback window in days.")
@click.option("--apply", "apply_weights", is_flag=True, help="Apply Bayesian weight proposals to desk_registry.")
@click.option("--min-resolved", default=20, show_default=True, help="Min resolved calls required before applying.")
def calibrate_desks_cmd(lookback_days: int, apply_weights: bool, min_resolved: int) -> None:
    """Computes empirical hit rate, IC, Brier score, and Bayesian desk weight proposals."""
    from bfc.ops.learning import apply_calibrated_weights, calibrate_all_desks

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = calibrate_all_desks(db, lookback_days=lookback_days)
        click.echo(json.dumps({k: v for k, v in res.items() if k != "results"}, indent=2))
        if apply_weights:
            applied = apply_calibrated_weights(db, min_resolved=min_resolved, actor="cli")
            click.echo(json.dumps(applied, indent=2))
    finally:
        db.close()


@main.command("run-postmortems")
@click.option("--limit", default=12, show_default=True, help="Max new post-mortems to generate.")
@click.option("--use-llm", is_flag=True, help="Use OpenRouter fast tier to synthesize root cause & lesson rules.")
def run_postmortems_cmd(limit: int, use_llm: bool) -> None:
    """Generates closed-loop post-mortem lessons from big directional misses/wins & stop-outs."""
    from bfc.llm.router import LLMRouter
    from bfc.ops.learning import generate_postmortems

    settings = load_settings()
    db = Database.from_settings(settings)
    router = LLMRouter(settings) if use_llm else None
    try:
        res = generate_postmortems(db, router=router, limit=limit)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("build-sec-intel")
@click.option("--diff-limit", default=1000, show_default=True, help="Max new QoQ SEC filing diffs to compute.")
@click.option("--embed-limit", default=800, show_default=True, help="Max filings to chunk & index into pgvector.")
def build_sec_intel_cmd(diff_limit: int, embed_limit: int) -> None:
    """Computes Lazy Prices QoQ SEC filing diffs, pgvector embeddings & dilution radar."""
    from bfc.ingest.sec_intelligence import (
        compute_all_sec_diffs,
        index_sec_embeddings,
        scan_dilution_filings,
    )

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        diffs = compute_all_sec_diffs(db, limit=diff_limit)
        dil = scan_dilution_filings(db)
        emb = index_sec_embeddings(db, limit=embed_limit)
        click.echo(json.dumps({"diffs": diffs, "dilution": dil, "embeddings": emb}, indent=2))
    finally:
        db.close()


@main.command("build-options-surface")
@click.option("--lookback-hours", default=72, show_default=True, help="Hours of chain snapshots to aggregate.")
def build_options_surface_cmd(lookback_hours: int) -> None:
    """Aggregates options_chain_snapshots into daily IV30, skew, IV Rank & UOA scores."""
    from bfc.ingest.options_surface import build_daily_options_surface

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = build_daily_options_surface(db, lookback_hours=lookback_hours)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("backfill-historical-iv")
@click.option("--days", default=750, show_default=True, help="Calendar days of options_bars_1d to invert via Black-Scholes.")
def backfill_historical_iv_cmd(days: int) -> None:
    """Inverts Black-Scholes historical ATM IV from options_bars_1d and computes true 252D IV Rank."""
    from bfc.ops.options_vol_history import backfill_historical_iv_from_bars

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = backfill_historical_iv_from_bars(db, days=days)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("ingest-sec-ftd")
@click.option("--archives", default=3, show_default=True, help="Number of recent semi-monthly SEC FTD archives.")
def ingest_sec_ftd_cmd(archives: int) -> None:
    """Ingests official free SEC Fails-to-Deliver (FTD) settlement data & 60D z-scores."""
    from bfc.ingest.sec_ftd import ingest_recent_sec_ftds

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_recent_sec_ftds(settings, db, archives_to_load=archives)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("ingest-macro-history")
@click.option("--years", default=20, show_default=True, help="Years of daily/weekly FRED macro series to backfill.")
def ingest_macro_history_cmd(years: int) -> None:
    """Backfills 20Y FRED macro/credit time series and classifies daily macro regimes."""
    from bfc.ingest.macro_history import ingest_fred_macro_history

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_fred_macro_history(settings, db, years=years)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("ingest-earnings-history")
@click.option("--limit", default=750, show_default=True, help="Max equities to backfill quarterly earnings surprises.")
@click.option("--quarters", default=16, show_default=True, help="Quarters of earnings surprise history per ticker.")
def ingest_earnings_history_cmd(limit: int, quarters: int) -> None:
    """Backfills multi-year quarterly EPS/Revenue actual vs. consensus beat/miss streaks."""
    from bfc.ingest.earnings_history import ingest_earnings_history

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_earnings_history(settings, db, limit=limit, quarters=quarters)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("ingest-activist-13dg")
@click.option("--limit", default=350, show_default=True, help="Max companies to scan for SC 13D/13G >5% stakes.")
@click.option("--lookback-days", default=540, show_default=True, help="Filing lookback window in days.")
def ingest_activist_13dg_cmd(limit: int, lookback_days: int) -> None:
    """Ingests official free SEC Schedule 13D / 13G activist & >5% stake filings."""
    from bfc.ingest.activist_13dg import ingest_activist_13dg

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_activist_13dg(settings, db, limit=limit, lookback_days=lookback_days)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("ingest-alpaca-hourly")
@click.option("--equity-limit", default=800, show_default=True, help="Top liquid equities to pull hourly bars for.")
@click.option("--days", default=45, show_default=True, help="Days of 1-hour OHLCV + VWAP history to pull.")
def ingest_alpaca_hourly_cmd(equity_limit: int, days: int) -> None:
    """Ingests hourly OHLCV + VWAP bars via Alpaca Market Data (SIP when Algo Trader Plus active, else IEX)."""
    from bfc.ingest.alpaca_intraday import ingest_alpaca_hourly_bars

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_alpaca_hourly_bars(settings, db, equity_limit=equity_limit, days=days)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("check-alpaca-feed")
def check_alpaca_feed_cmd() -> None:
    """Probes live Alpaca Market Data feed entitlements (SIP equities + OPRA options)."""
    from bfc.ops.alpaca_market_data import probe_alpaca_market_data_entitlement

    settings = load_settings()
    res = probe_alpaca_market_data_entitlement(
        settings.alpaca_api_key, settings.alpaca_api_secret, force_refresh=True
    )
    click.echo(json.dumps(res, indent=2))


@main.command("monitor-intraday")
@click.option("--force", is_flag=True, help="Run even outside regular US market hours (09:30-16:05 ET).")
@click.option("--no-exits", is_flag=True, help="Refresh live marks without executing stop/target exits.")
@click.option("--with-options", is_flag=True, help="Force active OPRA options chain refresh on this tick.")
@click.option("--user", "user_handle", default="bud", show_default=True, help="Owner handle for Alpaca routing.")
def monitor_intraday_cmd(force: bool, no_exits: bool, with_options: bool, user_handle: str) -> None:
    """Syncs live SIP prices across all ~740 equities, refreshes active OPRA chains, and monitors stops/targets."""
    from bfc.ops.alpaca_market_data import sync_live_marks_and_monitor

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = sync_live_marks_and_monitor(
            db,
            settings,
            user_handle=user_handle,
            execute_exits=not no_exits,
            force=force,
            sync_universe_bars=True,
            sync_active_options=True if with_options else None,
        )
        if not res.get("skipped") and not no_exits:
            from datetime import datetime, timezone
            from bfc.ops.auto_executor import run_user_mandate_auto_execution

            now_m = datetime.now(timezone.utc).minute
            if with_options or (now_m % 15 < 5):
                app_db = Database.from_settings(settings, use_app_role=True)
                try:
                    exec_res = run_user_mandate_auto_execution(
                        db, app_db, settings, user_handle=user_handle
                    )
                    res["personal_mandate_exec"] = exec_res
                    from bfc.ops.held_alerts import scan_and_dispatch_held_alerts

                    res["held_alerts"] = scan_and_dispatch_held_alerts(
                        db,
                        app_db,
                        settings,
                        user_handle=user_handle,
                        send_email=True,
                        auto_exec_result=exec_res,
                    )
                except Exception as exc:  # noqa: BLE001
                    res["personal_mandate_exec"] = {"error": str(exc)[:180]}
                finally:
                    app_db.close()
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("check-held-alerts")
@click.option("--handle", default="bud", show_default=True)
@click.option("--no-email", is_flag=True, help="Insert deduped in-app alerts without sending email.")
def check_held_alerts_cmd(handle: str, no_email: bool) -> None:
    """Scans held Paper Book positions & watchlists for instant SEC/OPRA/execution alerts."""
    from bfc.ops.held_alerts import scan_and_dispatch_held_alerts

    settings = load_settings()
    db = Database.from_settings(settings)
    app_db = Database.from_settings(settings, use_app_role=True)
    try:
        res = scan_and_dispatch_held_alerts(db, app_db, settings, user_handle=handle, send_email=not no_email)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        app_db.close()
        db.close()


@main.command("auto-execute-mandate")
@click.option("--user", "user_handle", default="bud", show_default=True)
@click.option("--dry-run", is_flag=True, help="Preview mandate actions without executing orders.")
def auto_execute_mandate_cmd(user_handle: str, dry_run: bool) -> None:
    """Runs autonomous Paper-Trading mandate execution (auto-exits + auto-entries) for a user."""
    from bfc.ops.auto_executor import run_user_mandate_auto_execution

    settings = load_settings()
    admin_db = Database.from_settings(settings, use_app_role=False)
    app_db = Database.from_settings(settings, use_app_role=True)
    try:
        res = run_user_mandate_auto_execution(admin_db, app_db, settings, user_handle=user_handle, dry_run=dry_run)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        admin_db.close()
        app_db.close()


@main.command("sync-premarket-brief")
def sync_premarket_brief_cmd() -> None:
    """Refreshes live US equity futures, pre-market movers, Macro Strategist, macro calendar & news (~9:00 AM ET)."""
    from bfc.ops.macro_strategist import run_daily_macro_strategist, sync_us_macro_catalyst_calendar
    from bfc.ops.premarket_pulse import sync_premarket_pulse

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = sync_premarket_pulse(db, settings)
        macro_headline = None
        macro_cal_n = 0
        try:
            mb = run_daily_macro_strategist(settings, db, force=False, refresh_fred=True)
            macro_headline = mb.get("headline")
            cal_res = sync_us_macro_catalyst_calendar(settings, db, days_ahead=60)
            macro_cal_n = int(cal_res.get("events_saved") or 0)
        except Exception as exc:  # noqa: BLE001
            macro_headline = f"error: {exc}"
        summary = {
            "updated_et": res.get("updated_et"),
            "session": (res.get("session") or {}).get("label"),
            "bias": (res.get("narrative") or {}).get("bias_label"),
            "futures_ok": sum(1 for f in (res.get("futures") or []) if f.get("price") is not None),
            "headlines": len(res.get("headlines") or []),
            "movers_checked": (res.get("movers") or {}).get("checked", 0),
            "macro_strategist_headline": macro_headline,
            "macro_calendar_events": macro_cal_n,
        }
        click.echo(json.dumps(summary, indent=2))
    finally:
        db.close()


@main.command("sync-macro-strategist")
@click.option("--force", is_flag=True, help="Re-generate today's Macro Strategist brief even if already cached.")
@click.option("--no-fred", is_flag=True, help="Skip incremental FRED download and use existing DB series.")
def sync_macro_strategist_cmd(force: bool, no_fred: bool) -> None:
    """Runs the 1-call/day Top-Down Macro & Cross-Asset Strategist + US Macro Catalyst Calendar."""
    from bfc.ops.macro_strategist import run_daily_macro_strategist, sync_us_macro_catalyst_calendar

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = run_daily_macro_strategist(settings, db, force=force, refresh_fred=not no_fred)
        res["macro_calendar_synced"] = sync_us_macro_catalyst_calendar(settings, db, days_ahead=60)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("sync-live-prices")
@click.option("--force", is_flag=True, help="Run even outside regular US market hours.")
@click.option("--with-options", is_flag=True, help="Also refresh live OPRA chains for active approvals & watchlists.")
@click.option("--max-opt-tickers", default=40, show_default=True)
def sync_live_prices_cmd(force: bool, with_options: bool, max_opt_tickers: int) -> None:
    """Refreshes live SIP equity prices across all ~740 stocks (and optional live OPRA chains)."""
    from bfc.ops.alpaca_market_data import sync_active_opra_options_chains, sync_universe_live_sip_bars

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        out = {"equities": sync_universe_live_sip_bars(db, settings, force=force)}
        if with_options:
            out["options"] = sync_active_opra_options_chains(db, settings, max_tickers=max_opt_tickers, force=force)
        click.echo(json.dumps(out, indent=2))
    finally:
        db.close()


@main.command("poll-sec-live")
@click.option("--lookback-days", default=1, show_default=True, help="Days back to scan SEC EDGAR EFTS stream.")
@click.option("--max-downloads", default=35, show_default=True, help="Max new primary SEC documents to download per poll.")
@click.option("--no-alerts", is_flag=True, help="Ingest filings without emitting notification bell alerts.")
def poll_sec_live_cmd(lookback_days: int, max_downloads: int, no_alerts: bool) -> None:
    """Polls real-time SEC EDGAR EFTS for fresh 8-K, 10-K, 10-Q, S-3 & 13D/G filings across covered companies."""
    from bfc.ingest.sec_live_poller import poll_sec_live_filings

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = poll_sec_live_filings(
            db,
            settings,
            lookback_days=lookback_days,
            max_downloads=max_downloads,
            emit_alerts=not no_alerts,
        )
        if not no_alerts and int(res.get("filings_inserted") or 0) > 0:
            from bfc.ops.held_alerts import scan_and_dispatch_held_alerts

            app_db = Database.from_settings(settings, use_app_role=True)
            try:
                with db.connection() as conn:
                    urows = conn.execute("SELECT handle FROM users WHERE is_active").fetchall()
                res["held_sec_alerts"] = [
                    scan_and_dispatch_held_alerts(db, app_db, settings, user_handle=u["handle"], send_email=True)
                    for u in urows
                ]
            except Exception as exc:  # noqa: BLE001
                res["held_sec_alerts_error"] = str(exc)[:180]
            finally:
                app_db.close()
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("reverify-provenance")
@click.option("--hours", default=48, show_default=True, help="Hours of failed verdicts to re-verify.")
@click.option("--apply", is_flag=True, help="Persist verified_provenance=TRUE updates (default is dry-run).")
@click.option("--limit", default=None, type=int, help="Optional max failed verdicts to inspect.")
def reverify_provenance_cmd(hours: int, apply: bool, limit: int | None) -> None:
    """Re-verifies recent failed desk verdicts against point-in-time evidence snapshots (zero LLM cost)."""
    from bfc.ops.provenance_reverify import reverify_recent_provenance

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = reverify_recent_provenance(db, hours=hours, apply=apply, limit=limit)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("seed-real-economy")
def seed_real_economy_cmd() -> None:
    """Upserts the curated 200-name Real Economy & Mid-Cap Cyclicals pack (incl. Chemours CC)."""
    from bfc.ingest.universe import REAL_ECONOMY_MIDCAP_200, upsert_universe_entries

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        n = upsert_universe_entries(db, REAL_ECONOMY_MIDCAP_200)
        click.echo(json.dumps({"pack": "real_economy_midcap_200", "upserted": n}, indent=2))
    finally:
        db.close()


@main.command("backfill-bear-critic")
@click.option("--min-peers", default=4, show_default=True, help="Minimum verified peer desks required.")
@click.option("--workers", default=10, show_default=True, help="Concurrent bear_critic worker threads.")
@click.option("--limit", default=200, show_default=True, help="Max missing companies to backfill per run.")
@click.option("--opus-top-n", default=20, show_default=True, help="Top-ADV missing names routed to Opus 5.5.")
def backfill_bear_critic_cmd(min_peers: int, workers: int, limit: int, opus_top_n: int) -> None:
    """Runs mandatory bear_critic on every covered company missing a fresh verified challenger verdict."""
    from bfc.ops.sweeper import backfill_missing_bear_critics

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = backfill_missing_bear_critics(
            db,
            settings,
            min_peer_desks=min_peers,
            workers=workers,
            limit=limit,
            opus_top_n=opus_top_n,
        )
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("sweep-stale")
@click.option("--limit", default=75, show_default=True, help="Max stalest stocks to refresh per nightly run.")
@click.option("--batch-size", default=15, show_default=True, help="Companies processed per batch.")
@click.option("--workers", default=10, show_default=True, help="Concurrent worker threads.")
def sweep_stale_cmd(limit: int, batch_size: int, workers: int) -> None:
    """Low-cost nightly rolling staleness refresh (cheap Tri-Lab models only, expired desks only)."""
    from bfc.ops.model_portfolios import rebalance_all_model_portfolios
    from bfc.ops.sweeper import UniverseSweeper, backfill_missing_bear_critics

    settings = load_settings()
    db = Database.from_settings(settings)

    def _run() -> dict:
        sweeper = UniverseSweeper(settings, db, batch_size=batch_size, workers=workers)
        sweep_res = sweeper.run(limit=limit, stale_rolling=True, opus_top_n=0)
        bear_res = backfill_missing_bear_critics(
            db, settings, min_peer_desks=4, workers=min(8, workers), limit=40, opus_top_n=0
        )
        rebal_res = rebalance_all_model_portfolios(db)
        return {
            "sweep": sweep_res,
            "bear_critic_self_heal": bear_res,
            "models_rebalanced": rebal_res.get("portfolios_processed", 0),
        }

    try:
        out = _record_job_run(db, "sweep-stale", _run)
        click.echo(json.dumps(out, indent=2, default=str))
    finally:
        db.close()


@main.command("ingest-transcripts")
@click.option("--years", default=10, show_default=True, help="Years of earnings call transcripts to load.")
@click.option("--embed-quarters", default=4, show_default=True, help="Recent quarters per company to index in pgvector.")
@click.option("--keep-cache", is_flag=True, help="Keep downloaded Parquet file in /tmp after ingestion.")
def ingest_transcripts_cmd(years: int, embed_quarters: int, keep_cache: bool) -> None:
    """Downloads & ingests up to 10 years of US earnings call transcripts (DefeatBeta HF, $0)."""
    from bfc.ingest.transcripts import ingest_earnings_transcripts

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = ingest_earnings_transcripts(
            db,
            years=years,
            embed_recent_quarters=embed_quarters,
            keep_cache=keep_cache,
        )
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("build-credit-context")
def build_credit_context_cmd() -> None:
    """Recomputes 20Y credit spread velocity/phases, Capitulation Index & company refi-risk profiles."""
    from bfc.ingest.macro_history import recompute_macro_regimes_from_db
    from bfc.ops.credit_context import build_all_company_refi_profiles

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        m_res = recompute_macro_regimes_from_db(db)
        r_res = build_all_company_refi_profiles(db)
        click.echo(json.dumps({"macro_regimes": m_res, "company_refi_profiles": r_res}, indent=2))
    finally:
        db.close()


@main.command("scan-alerts")
def scan_alerts_cmd() -> None:
    """Scans watchlists & consensus flips to generate notification bell alerts for all active users."""
    from bfc.ops.watchlists_alerts import scan_and_generate_alerts

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        with db.connection() as conn:
            handles = [
                str(r["handle"])
                for r in conn.execute("SELECT handle FROM users WHERE is_active = TRUE ORDER BY handle").fetchall()
            ]
        summary = {}
        for h in handles:
            summary[h] = scan_and_generate_alerts(db, user_handle=h)
        click.echo(json.dumps(summary, indent=2))
    finally:
        db.close()


def _record_job_run(db: Database, job_name: str, fn) -> dict:
    """Executes a chained pipeline job and records 1 clean observability row in `job_runs`."""
    import time as _time

    t0 = _time.time()
    job_id = None
    try:
        with db.connection() as conn:
            row = conn.execute(
                "INSERT INTO job_runs (job_name, status) VALUES (%s, 'running') RETURNING id",
                (job_name,),
            ).fetchone()
            job_id = row["id"] if row else None
            conn.commit()
    except Exception:  # noqa: BLE001
        job_id = None

    try:
        res = fn()
        status = res.get("_job_status", "ok") if isinstance(res, dict) else "ok"
        dt = round(_time.time() - t0, 2)
        if job_id is not None:
            with db.connection() as conn:
                conn.execute(
                    """
                    UPDATE job_runs
                    SET status = %s, finished_at = now(), duration_s = %s, details = %s::jsonb
                    WHERE id = %s
                    """,
                    (status, dt, json.dumps(res, default=str), job_id),
                )
                conn.commit()
        return res
    except Exception as exc:  # noqa: BLE001
        dt = round(_time.time() - t0, 2)
        if job_id is not None:
            try:
                with db.connection() as conn:
                    conn.execute(
                        """
                        UPDATE job_runs
                        SET status = 'failed', finished_at = now(), duration_s = %s, error_message = %s
                        WHERE id = %s
                        """,
                        (dt, str(exc)[:1000], job_id),
                    )
                    conn.commit()
            except Exception:  # noqa: BLE001
                pass
        raise


def check_market_data_freshness(db: Database, *, max_age_days: int = 4) -> dict:
    """Verifies SPY daily close and macro_regime_daily are fresh before allowing portfolio rebalancing."""
    from datetime import date as _date

    today = _date.today()
    with db.connection() as conn:
        spy_r = conn.execute(
            """
            SELECT MAX(b.ts)::date AS latest_spy_date
            FROM market_bars_1m b
            JOIN companies c ON c.id = b.company_id
            WHERE c.ticker = 'SPY'
            """
        ).fetchone()
        mac_r = conn.execute("SELECT MAX(obs_date) AS latest_macro_date FROM macro_regime_daily").fetchone()
    spy_d = spy_r["latest_spy_date"] if spy_r else None
    mac_d = mac_r["latest_macro_date"] if mac_r else None
    spy_age = (today - spy_d).days if spy_d else 999
    mac_age = (today - mac_d).days if mac_d else 999
    fresh = spy_age <= max_age_days and mac_age <= max(max_age_days + 3, 7)
    return {
        "fresh": fresh,
        "today": str(today),
        "latest_spy_date": str(spy_d) if spy_d else None,
        "spy_age_days": spy_age,
        "latest_macro_date": str(mac_d) if mac_d else None,
        "macro_age_days": mac_age,
    }


@main.command("ingest-fmp-intel")
@click.option("--limit", default=120, show_default=True, help="Active equities to refresh FMP Street Intel for.")
@click.option("--stale-hours", default=20, show_default=True, help="Refresh snapshots older than N hours.")
def ingest_fmp_intel_cmd(limit: int, stale_hours: int) -> None:
    """Ingests FMP /stable forward estimates, PT revisions, analyst grades, news & earnings calendar."""
    from bfc.ingest.fmp_intel import sync_fmp_earnings_calendar, sync_fmp_street_intel

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        cal = sync_fmp_earnings_calendar(settings, db, days_ahead=45)
        intel = sync_fmp_street_intel(settings, db, limit=limit, stale_hours=stale_hours)
        click.echo(json.dumps({"earnings_calendar": cal, "street_intel": intel}, indent=2))
    finally:
        db.close()


@main.command("ingest-massive-options")
@click.option("--limit", default=450, show_default=True, help="Equities to pull official OPRA snapshots & Greeks for.")
@click.option("--stale-hours", default=12, show_default=True, help="Refresh chains older than N hours.")
def ingest_massive_options_cmd(limit: int, stale_hours: int) -> None:
    """Ingests official OPRA options chains & Greeks from Massive (Polygon Options Starter)."""
    from bfc.ingest.massive_options import sync_massive_options_chains

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = sync_massive_options_chains(settings, db, limit=limit, stale_hours=stale_hours)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("backfill-fmp-history")
@click.option("--limit", default=750, show_default=True, help="Active equities to backfill 10Y FMP Street history for.")
@click.option("--force", is_flag=True, help="Re-fetch even if symbol already exists in analyst_estimates_history.")
def backfill_fmp_history_cmd(limit: int, force: bool) -> None:
    """Banks 10Y Wall Street grades, consensus estimates, ratios & EPS/Rev surprises permanently into Postgres."""
    from bfc.ingest.fmp_intel import backfill_fmp_historical_warehouse

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = backfill_fmp_historical_warehouse(settings, db, limit=limit, force=force)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("backfill-massive-options-history")
@click.option("--limit", default=250, show_default=True, help="Top liquid equities to backfill 2Y OPRA option bars for.")
@click.option("--years", default=2, show_default=True, help="Years of historical monthly OPRA option daily bars.")
@click.option("--force", is_flag=True, help="Re-fetch even if symbol already has >=100 rows in options_bars_1d.")
def backfill_massive_options_history_cmd(limit: int, years: int, force: bool) -> None:
    """Banks 2Y historical official OPRA daily option bars (ATM & +-7% monthly spread legs) into Postgres."""
    from bfc.ingest.massive_options import backfill_massive_historical_option_bars

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = backfill_massive_historical_option_bars(settings, db, limit=limit, years=years, force=force)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("run-morning")
@click.pass_context
def run_morning_cmd(ctx: click.Context) -> None:
    """Consolidated Morning Chain: ingest-free -> FMP Street Intel -> enrichment -> post-catalyst (Pre-Market Email fires at 9:00 AM ET after futures sync)."""
    settings = load_settings()
    db = Database.from_settings(settings)

    def _run() -> dict:
        steps = [
            ("ingest_free", lambda: ctx.invoke(ingest_free, edgar_limit=100, trials_limit=80)),
            ("fmp_intel", lambda: ctx.invoke(ingest_fmp_intel_cmd, limit=180, stale_hours=20)),
            ("enrichment", lambda: ctx.invoke(ingest_enrichment, limit=150)),
            ("post_catalyst", lambda: ctx.invoke(invalidate_post_catalyst_cmd, lookback_days=7, no_rescreen=False)),
        ]
        out: dict = {}
        for name, fn in steps:
            try:
                fn()
                out[name] = "ok"
            except Exception as exc:  # noqa: BLE001
                out[name] = f"err: {str(exc)[:200]}"
        return out

    try:
        res = _record_job_run(db, "morning", _run)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("run-daily-close")
@click.option("--skip-ingest", is_flag=True, help="Skip market/macro ingest (for smoke testing freshness + rebalance).")
@click.pass_context
def run_daily_close_cmd(ctx: click.Context, skip_ingest: bool) -> None:
    """Consolidated Post-Close Chain (strict dependency order): ingest -> macro/credit -> vol -> freshness assert -> rebalance -> alerts -> digest."""
    settings = load_settings()
    db = Database.from_settings(settings)

    def _run() -> dict:
        out: dict = {}
        if not skip_ingest:
            ingest_steps = [
                ("ingest_bars", lambda: ctx.invoke(ingest_market_free, bars_limit=800, period="1mo", options_limit=0 if settings.massive_api_key else 500)),
            ]
            if settings.massive_api_key:
                ingest_steps.append(("massive_options", lambda: ctx.invoke(ingest_massive_options_cmd, limit=500, stale_hours=12)))
            ingest_steps.extend(
                [
                    ("alpaca_1h", lambda: ctx.invoke(ingest_alpaca_hourly_cmd, equity_limit=220, days=7)),
                    ("macro_history", lambda: ctx.invoke(ingest_macro_history_cmd, years=1)),
                    ("credit_context", lambda: ctx.invoke(build_credit_context_cmd)),
                    ("vol_surface", lambda: ctx.invoke(build_options_surface_cmd, lookback_hours=48)),
                    ("finra_short_vol", lambda: ctx.invoke(ingest_tier1_alpha_cmd, only="finra", finra_days=5)),
                    ("sec_8k_daily", lambda: ctx.invoke(ingest_tier1_alpha_cmd, only="8k", limit_8k=120, lookback_8k=30)),
                ]
            )
            for name, fn in ingest_steps:
                try:
                    fn()
                    out[name] = "ok"
                except Exception as exc:  # noqa: BLE001
                    out[name] = f"err: {str(exc)[:200]}"

        fresh = check_market_data_freshness(db, max_age_days=4)
        out["freshness"] = fresh
        if not fresh["fresh"]:
            out["_job_status"] = "skipped_stale"
            return out

        for name, fn in [
            ("backfill_bear_critic", lambda: ctx.invoke(backfill_bear_critic_cmd, min_peers=4, workers=8, limit=60, opus_top_n=10)),
            ("evaluate_consensus", lambda: ctx.invoke(evaluate_consensus_cmd)),
            ("rebalance_models", lambda: ctx.invoke(rebalance_models_cmd, code="")),
            ("scan_alerts", lambda: ctx.invoke(scan_alerts_cmd)),
            ("daily_postmortems", lambda: ctx.invoke(generate_postmortems_cmd, limit=6, no_llm=False)),
        ]:
            try:
                fn()
                out[name] = "ok"
            except Exception as exc:  # noqa: BLE001
                out[name] = f"err: {str(exc)[:200]}"

        if settings.resend_api_key and not skip_ingest:
            try:
                ctx.invoke(send_digest_cmd, handle="", session="Post-Close Recap")
                out["post_close_digest"] = "ok"
            except Exception as exc:  # noqa: BLE001
                out["post_close_digest"] = f"err: {str(exc)[:200]}"
        return out

    try:
        res = _record_job_run(db, "daily-close", _run)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("run-weekly")
@click.pass_context
def run_weekly_cmd(ctx: click.Context) -> None:
    """Consolidated Sunday Warehouse & Calibration Chain (single ordered sequence)."""
    settings = load_settings()
    db = Database.from_settings(settings)

    def _run() -> dict:
        out: dict = {}
        steps = [
            ("relations", lambda: ctx.invoke(build_relations, min_corr=0.45, top_k=5)),
            ("sec_financials", lambda: ctx.invoke(ingest_sec_financials, limit=750, years=6)),
            ("sec_corpus", lambda: ctx.invoke(ingest_sec_corpus, limit=150, forms="10-K,10-Q,8-K,S-3", per_form=3, form4_limit=25, skip_form4=False)),
            ("funds_13f", lambda: ctx.invoke(ingest_13f, quarters=2)),
            ("sec_intel", lambda: ctx.invoke(build_sec_intel_cmd, diff_limit=1500, embed_limit=1500)),
            ("sec_ftd", lambda: ctx.invoke(ingest_sec_ftd_cmd, archives=2)),
            ("earnings", lambda: ctx.invoke(ingest_earnings_history_cmd, limit=750, quarters=16)),
            ("activist_13dg", lambda: ctx.invoke(ingest_activist_13dg_cmd, limit=350, lookback_days=180)),
            ("transcripts", lambda: ctx.invoke(ingest_transcripts_cmd, years=2, embed_quarters=4, keep_cache=False)),
            ("tier1_weekly", lambda: ctx.invoke(ingest_tier1_alpha_cmd, only="cftc,fda,debt,segments", limit_segments=150)),
            ("calibrate_desks", lambda: ctx.invoke(calibrate_desks_cmd, lookback_days=180, apply_weights=False, min_resolved=25)),
            ("regime_weights", lambda: ctx.invoke(build_regime_weights_cmd, lookback_days=180)),
            ("postmortems", lambda: ctx.invoke(run_postmortems_cmd, limit=15, use_llm=True)),
        ]
        for name, fn in steps:
            try:
                fn()
                out[name] = "ok"
            except Exception as exc:  # noqa: BLE001
                out[f"{name}_error"] = str(exc)[:200]
        return out

    try:
        res = _record_job_run(db, "weekly", _run)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("bootstrap-regime-weights")
@click.option("--years", default=15, show_default=True, help="Years of daily bars + macro regimes for walk-forward bootstrap.")
def bootstrap_regime_weights_cmd(years: int) -> None:
    """Runs the 15-year strictly walk-forward quantitative regime bootstrap and refreshes blended regime weights."""
    from bfc.ops.meta_weighter import build_regime_weight_matrix, run_walkforward_regime_bootstrap

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        boot = run_walkforward_regime_bootstrap(db, years=years)
        blended = build_regime_weight_matrix(db)
        click.echo(json.dumps({"bootstrap": boot, "blended_matrix": blended}, indent=2, default=str))
    finally:
        db.close()


@main.command("build-regime-weights")
@click.option("--lookback-days", default=180, show_default=True)
def build_regime_weights_cmd(lookback_days: int) -> None:
    """Recomputes hierarchical Regime-Conditioned Meta-Weights, correlation discounts & Tri-Lab IC."""
    from bfc.ops.meta_weighter import build_regime_weight_matrix

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = build_regime_weight_matrix(db, lookback_days=lookback_days)
        click.echo(json.dumps(res, indent=2, default=str))
    finally:
        db.close()


@main.command("ingest-tier1-alpha")
@click.option("--only", default="all", help="Comma-sep subset: all | finra,cftc,fda,8k,debt,segments")
@click.option("--finra-days", default=45, show_default=True)
@click.option("--cftc-weeks", default=260, show_default=True)
@click.option("--limit-8k", default=250, show_default=True)
@click.option("--lookback-8k", default=180, show_default=True)
@click.option("--limit-segments", default=350, show_default=True)
def ingest_tier1_alpha_cmd(
    only: str,
    finra_days: int,
    cftc_weeks: int,
    limit_8k: int,
    lookback_8k: int,
    limit_segments: int,
) -> None:
    """Ingests Tier-1 primary datasets: FINRA Reg SHO Short Vol, CFTC COT, FDA Orange Book/AdComm, SEC 8-K, 10-K Debt Walls & FMP Segments."""
    from bfc.ingest.events_8k_fda import ingest_fda_orange_book_and_adcomm, ingest_sec_8k_events
    from bfc.ingest.positioning_finra_cftc import ingest_cftc_cot_weekly, ingest_finra_short_volume
    from bfc.ingest.segments_debt_wall import extract_debt_maturity_walls_from_10k, ingest_fmp_revenue_segments

    settings = load_settings()
    db = Database.from_settings(settings)
    parts = {p.strip().lower() for p in only.split(",") if p.strip()}
    run_all = "all" in parts
    out: dict = {}
    try:
        if run_all or "finra" in parts:
            out["finra_short_volume"] = ingest_finra_short_volume(db, trading_days=finra_days)
        if run_all or "cftc" in parts:
            out["cftc_cot_weekly"] = ingest_cftc_cot_weekly(db, weeks=cftc_weeks)
        if run_all or "fda" in parts:
            out["fda_orange_book_adcomm"] = ingest_fda_orange_book_and_adcomm(db)
        if run_all or "debt" in parts:
            out["debt_maturity_walls_10k"] = extract_debt_maturity_walls_from_10k(db)
        if run_all or "8k" in parts:
            out["sec_8k_events"] = ingest_sec_8k_events(db, settings, limit_companies=limit_8k, lookback_days=lookback_8k)
        if run_all or "segments" in parts:
            out["fmp_revenue_segments"] = ingest_fmp_revenue_segments(db, settings, limit_companies=limit_segments)
        click.echo(json.dumps(out, indent=2, default=str))
    finally:
        db.close()


@main.command("migrate")
@click.option("--db-dir", default="db", show_default=True, help="Directory containing numbered SQL migrations.")
def migrate_cmd(db_dir: str) -> None:
    """Idempotently applies all numbered SQL migrations (`04_*.sql`..`33_*.sql`) in order."""
    import re

    settings = load_settings()
    db = Database.from_settings(settings)
    root = Path(db_dir)
    if not root.exists():
        root = Path("/app/db")
    sql_files = sorted(
        [p for p in root.glob("*.sql") if re.match(r"^\d{2}_", p.name)],
        key=lambda p: p.name,
    )
    applied: list[str] = []
    skipped = 0
    try:
        with db.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.commit()
            done = {
                str(r["filename"])
                for r in conn.execute("SELECT filename FROM schema_migrations").fetchall()
            }
            for fp in sql_files:
                if fp.name in done:
                    skipped += 1
                    continue
                sql = fp.read_text(encoding="utf-8")
                conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s) ON CONFLICT DO NOTHING", (fp.name,))
                conn.commit()
                applied.append(fp.name)
        click.echo(json.dumps({"applied": applied, "skipped": skipped, "total": len(sql_files)}, indent=2))
    finally:
        db.close()


@main.command("load-desks")
@click.option("--desks-dir", default="desks", show_default=True, help="Directory containing custom YAML desk files.")
def load_desks_cmd(desks_dir: str) -> None:
    """Registers enabled custom specialist desk definitions from `./desks/*.yaml`."""
    from bfc.plugins.base import load_custom_desks_from_dir

    settings = load_settings()
    db = Database.from_settings(settings)
    try:
        res = load_custom_desks_from_dir(db, desks_dir=desks_dir)
        click.echo(json.dumps(res, indent=2))
    finally:
        db.close()


@main.command("init")
@click.option("--tickers", default="", help="Comma-separated tickers to track (e.g. NVDA,AAPL,MSFT,ZION,WAL).")
@click.option("--packs", default="", help="Optional starter packs (e.g. us_regional_banks,crypto_top_30).")
@click.option("--fdic/--no-fdic", default=True, show_default=True, help="Ingest official free FDIC Call Reports for banks.")
@click.option("--sweep/--no-sweep", default=True, show_default=True, help="Run initial multi-desk AI research sweep.")
@click.option("--workers", default=12, show_default=True, help="Concurrent worker threads for initial sweep.")
def init_cmd(tickers: str, packs: str, fdic: bool, sweep: bool, workers: int) -> None:
    """One-command localhost onboarding: seeds your chosen stocks, ingests free market/FDIC data, and sweeps."""
    from bfc.ingest.fdic_banks import ingest_fdic_call_reports, match_banks_to_fdic_certs, seed_regional_bank_universe
    from bfc.ops.model_portfolios import rebalance_all_model_portfolios
    from bfc.ops.sweeper import UniverseSweeper

    settings = load_settings()
    db = Database.from_settings(settings)
    chosen_tickers = [t.strip().upper() for t in tickers.split(",") if t.strip()]
    chosen_packs = [p.strip().lower() for p in packs.split(",") if p.strip()]
    summary: dict = {"tickers_seeded": [], "packs": chosen_packs}

    try:
        # Ensure local user profile `bud` exists for localhost mode
        with db.connection() as conn:
            u = conn.execute("SELECT id FROM users WHERE handle = 'bud'").fetchone()
            if not u:
                u = conn.execute(
                    "INSERT INTO users (handle, display_name, role, is_active) VALUES ('bud', 'Local Investor', 'admin', TRUE) RETURNING id"
                ).fetchone()
                conn.execute(
                    "INSERT INTO user_profiles (user_id, universe_packs, min_adv_usd) VALUES (%s, ARRAY['sp500','nasdaq100','us_regional_banks'], 0) ON CONFLICT DO NOTHING",
                    (u["id"],),
                )
            for tkr in chosen_tickers:
                row = conn.execute(
                    """
                    INSERT INTO companies (ticker, name, sector, is_etf, is_active)
                    VALUES (%s, %s, 'Unknown', FALSE, TRUE)
                    ON CONFLICT (ticker) DO UPDATE SET is_active = TRUE
                    RETURNING id
                    """,
                    (tkr, tkr),
                ).fetchone()
                if row:
                    conn.execute(
                        "INSERT INTO universe_pack_members (pack_code, company_id) VALUES ('sp500', %s) ON CONFLICT DO NOTHING",
                        (row["id"],),
                    )
                    summary["tickers_seeded"].append(tkr)
            conn.commit()

        if "us_regional_banks" in chosen_packs:
            summary["regional_banks"] = seed_regional_bank_universe(db)
        if fdic:
            summary["fdic_match"] = match_banks_to_fdic_certs(db)
            summary["fdic_reports"] = ingest_fdic_call_reports(db, quarters=8)

        # Free Yahoo 1Y prices + metadata/news enrichment
        yi = YahooFreeIngestor(db)
        ei = FreeEnrichmentIngestor(db)
        summary["bars"] = yi.backfill_daily_bars_and_adv(limit=max(40, len(chosen_tickers) + 20), period="1y")
        summary["enrichment"] = ei.enrich_companies(limit=max(40, len(chosen_tickers) + 20), prioritize_explorations=False)

        if sweep:
            sweep_list = list(chosen_tickers)
            if not sweep_list and chosen_packs:
                with db.connection() as conn:
                    sweep_list = [
                        str(r["ticker"])
                        for r in conn.execute(
                            """
                            SELECT c.ticker FROM companies c
                            JOIN universe_pack_members pm ON pm.company_id = c.id
                            WHERE c.is_active AND pm.pack_code = ANY(%s)
                            LIMIT 30
                            """,
                            (chosen_packs,),
                        ).fetchall()
                    ]
            if sweep_list:
                sw = UniverseSweeper(settings, db, workers=workers, batch_size=min(20, len(sweep_list)))
                summary["sweep"] = sw.run(tickers=sweep_list, opus_top_n=0, skip_price_preflight=True)
                summary["models"] = rebalance_all_model_portfolios(db)

        summary["next_step"] = "Open http://localhost:8000 in your browser!"
        click.echo(json.dumps(summary, indent=2, default=str))
    finally:
        db.close()


if __name__ == "__main__":
    main()
