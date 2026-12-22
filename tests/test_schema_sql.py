"""Static integrity tests for schema.sql, seed_desks_and_packs.sql, and desk prompts."""

from pathlib import Path
import re

from bfc.agents.prompts import DESK_MANDATES

ROOT = Path(__file__).resolve().parent.parent


def test_all_seeded_desks_have_prompts():
    seed_sql = (ROOT / "db" / "seed_desks_and_packs.sql").read_text(encoding="utf-8")
    # Extract desk codes inserted into desk_registry
    matches = re.findall(r"\('([a-z0-9_]+)',\s*'[^']+',\s*'(?:price_flow|fundamental_credit|derivatives_macro|domain_conditional|risk_critic)'", seed_sql)
    assert len(matches) == 19  # 15 core + 4 conditional biotech desks
    for code in matches:
        assert code in DESK_MANDATES, f"Seeded desk '{code}' missing system prompt in bfc/agents/prompts.py"


def test_schema_enables_rls_and_creates_consensus_views():
    schema_sql = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    for required in [
        "CREATE EXTENSION IF NOT EXISTS timescaledb",
        "CREATE EXTENSION IF NOT EXISTS vector",
        "create_hypertable('market_bars_1m'",
        "create_hypertable('options_chain_snapshots'",
        "ALTER TABLE user_profiles   ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE user_portfolios ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE user_trades     ENABLE ROW LEVEL SECURITY",
        "CREATE OR REPLACE VIEW v_user_consensus_signals",
        "CREATE OR REPLACE VIEW v_shared_peer_trades",
        "CREATE OR REPLACE FUNCTION fn_claim_next_desk_intent",
        "CREATE OR REPLACE FUNCTION fn_invalidate_company_verdicts",
    ]:
        assert required in schema_sql, f"Missing expected SQL construct: {required}"
