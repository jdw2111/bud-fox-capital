-- =============================================================================
-- Bud Fox Capital — Dual-Graph Memory, Time-Series & Multi-User RLS Schema
-- Target: PostgreSQL 16 + TimescaleDB + pgvector
--
-- Architecture:
--   Layer A — Shared Security Master & Factor Graph (globally shared)
--   Layer B — Research & Conviction Graph (per-cycle reasoning, ARTEX pattern)
--   Layer C — Multi-User Profiles, Portfolios & Opt-In Sharing (with RLS)
--   Layer D — Deterministic Consensus Views & Worker Lease Functions
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- -----------------------------------------------------------------------------
-- 0. Common triggers & session helpers
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS trigger AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Reads the authenticated user UUID set per transaction/request by the API:
--   SET LOCAL app.current_user_id = '<uuid>';
CREATE OR REPLACE FUNCTION bfc_current_user_id() RETURNS UUID AS $$
BEGIN
    RETURN NULLIF(current_setting('app.current_user_id', true), '')::UUID;
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$ LANGUAGE plpgsql STABLE;

-- =============================================================================
-- LAYER A: SHARED SECURITY MASTER & FACTOR GRAPH
-- =============================================================================

CREATE TABLE IF NOT EXISTS companies (
    id                 BIGSERIAL PRIMARY KEY,
    ticker             TEXT NOT NULL UNIQUE,
    name               TEXT NOT NULL,
    cik                TEXT,
    cusip              TEXT,
    isin               TEXT,
    exchange           TEXT,
    sector             TEXT NOT NULL DEFAULT 'Unknown',
    industry           TEXT NOT NULL DEFAULT 'Unknown',
    market_cap_usd     BIGINT,
    adv_usd_20d        BIGINT,
    is_etf             BOOLEAN NOT NULL DEFAULT false,
    is_clinical_stage  BOOLEAN NOT NULL DEFAULT false,
    is_active          BOOLEAN NOT NULL DEFAULT true,
    metadata           JSONB NOT NULL DEFAULT '{}',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_companies_sector   ON companies(sector) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_companies_industry ON companies(industry) WHERE is_active;
CREATE INDEX IF NOT EXISTS idx_companies_cik      ON companies(cik) WHERE cik IS NOT NULL;
DROP TRIGGER IF EXISTS trg_companies_upd ON companies;
CREATE TRIGGER trg_companies_upd BEFORE UPDATE ON companies
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TABLE IF NOT EXISTS universe_packs (
    code        TEXT PRIMARY KEY,          -- 'sp500', 'nasdaq100', 'dow30', 'healthcare_biotech_200', 'macro_credit_etfs'
    name        TEXT NOT NULL,
    description TEXT,
    daily_trigger_cap INT NOT NULL DEFAULT 20,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS universe_pack_members (
    pack_code   TEXT NOT NULL REFERENCES universe_packs(code) ON DELETE CASCADE,
    company_id  BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    weight_pct  NUMERIC(8,4),
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (pack_code, company_id)
);
CREATE INDEX IF NOT EXISTS idx_pack_members_company ON universe_pack_members(company_id);

CREATE TABLE IF NOT EXISTS instruments (
    id              BIGSERIAL PRIMARY KEY,
    company_id      BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL CHECK (kind IN ('equity','option_contract','bond','etf','index')),
    symbol          TEXT NOT NULL,          -- e.g. 'NVDA', 'NVDA260116C00150000', CUSIP for bond
    option_right    TEXT CHECK (option_right IN ('C','P')),
    strike          NUMERIC(14,4),
    expiry_date     DATE,
    coupon_pct      NUMERIC(6,3),
    maturity_date   DATE,
    metadata        JSONB NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kind, symbol)
);
CREATE INDEX IF NOT EXISTS idx_instruments_company ON instruments(company_id, kind);
DROP TRIGGER IF EXISTS trg_instruments_upd ON instruments;
CREATE TRIGGER trg_instruments_upd BEFORE UPDATE ON instruments
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Supply chain, peer, competitor, and sector-proxy links across companies
CREATE TABLE IF NOT EXISTS company_relations (
    src_company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    dst_company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    rel            TEXT NOT NULL CHECK (rel IN ('peer','supplier','customer','competitor','credit_proxy','sector_etf')),
    confidence     NUMERIC(4,3) NOT NULL DEFAULT 0.800,
    source         TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (src_company_id, rel, dst_company_id),
    CONSTRAINT ck_comprel_noself CHECK (src_company_id <> dst_company_id)
);

-- Catalysts & events (earnings, FDA PDUFA, AdComm, Phase 1/2/3 readouts, S-3 shelves)
CREATE TABLE IF NOT EXISTS corporate_events (
    id            BIGSERIAL PRIMARY KEY,
    company_id    BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    event_type    TEXT NOT NULL CHECK (event_type IN (
                      'earnings','fda_pdufa','fda_adcomm','clinical_readout',
                      's3_shelf','atm_offering','dividend','split','m_and_a','credit_rating','macro'
                  )),
    title         TEXT NOT NULL,
    event_date    DATE,
    event_ts      TIMESTAMPTZ,
    is_binary     BOOLEAN NOT NULL DEFAULT false,
    external_id   TEXT,                     -- e.g. NCT number from ClinicalTrials.gov or SEC accession
    payload       JSONB NOT NULL DEFAULT '{}',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, event_type, external_id)
);
CREATE INDEX IF NOT EXISTS idx_events_upcoming ON corporate_events(company_id, event_date) WHERE event_date IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_binary   ON corporate_events(event_date) WHERE is_binary;

-- Immutable point-in-time evidence snapshots (replaces ARTEX HTTP traffic archives)
CREATE TABLE IF NOT EXISTS evidence_snapshots (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id    BIGINT REFERENCES companies(id) ON DELETE SET NULL,
    source_vendor TEXT NOT NULL,            -- 'massive', 'thetadata', 'fmp', 'unusual_whales', 'edgar', 'clinicaltrials'
    snapshot_kind TEXT NOT NULL,            -- 'quote', 'option_chain', 'financials', 'filing_excerpt', 'trial_record', 'flow'
    as_of_ts      TIMESTAMPTZ NOT NULL DEFAULT now(),
    sha256        TEXT NOT NULL,
    payload       JSONB,                    -- inline JSON for small/medium receipts
    r2_uri        TEXT,                     -- optional Cloudflare R2 object URI for large chain blobs
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_evidence_company_ts ON evidence_snapshots(company_id, as_of_ts DESC);

-- Time-Series Hypertable 1: Equities & ETF 1-minute OHLCV bars
CREATE TABLE IF NOT EXISTS market_bars_1m (
    ts          TIMESTAMPTZ NOT NULL,
    company_id  BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    open        NUMERIC(14,4) NOT NULL,
    high        NUMERIC(14,4) NOT NULL,
    low         NUMERIC(14,4) NOT NULL,
    close       NUMERIC(14,4) NOT NULL,
    volume      BIGINT NOT NULL,
    vwap        NUMERIC(14,4),
    PRIMARY KEY (company_id, ts)
);
SELECT create_hypertable('market_bars_1m', 'ts', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);
ALTER TABLE market_bars_1m SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'company_id',
    timescaledb.compress_orderby = 'ts DESC'
);
SELECT add_compression_policy('market_bars_1m', INTERVAL '14 days', if_not_exists => TRUE);

-- Time-Series Hypertable 2: Periodic Options Chain Snapshots (15-30 min + EOD)
CREATE TABLE IF NOT EXISTS options_chain_snapshots (
    ts              TIMESTAMPTZ NOT NULL,
    company_id      BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    contract_symbol TEXT NOT NULL,
    expiry_date     DATE NOT NULL,
    strike          NUMERIC(12,4) NOT NULL,
    option_right    CHAR(1) NOT NULL CHECK (option_right IN ('C','P')),
    bid             NUMERIC(12,4),
    ask             NUMERIC(12,4),
    last_price      NUMERIC(12,4),
    volume          INTEGER,
    open_interest   INTEGER,
    iv              NUMERIC(8,5),
    delta           NUMERIC(7,5),
    gamma           NUMERIC(8,6),
    theta           NUMERIC(8,5),
    vega            NUMERIC(8,5),
    underlying_px   NUMERIC(14,4),
    PRIMARY KEY (company_id, ts, contract_symbol)
);
SELECT create_hypertable('options_chain_snapshots', 'ts', chunk_time_interval => INTERVAL '3 days', if_not_exists => TRUE);
ALTER TABLE options_chain_snapshots SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'company_id, option_right',
    timescaledb.compress_orderby = 'ts DESC, expiry_date, strike'
);
SELECT add_compression_policy('options_chain_snapshots', INTERVAL '7 days', if_not_exists => TRUE);

-- Vector store for SEC filings, earnings call transcripts, and news chunks
CREATE TABLE IF NOT EXISTS document_embeddings (
    id            BIGSERIAL PRIMARY KEY,
    company_id    BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    doc_type      TEXT NOT NULL,            -- '10k','10q','8k','s3','transcript','news','clinical_trial'
    published_at  TIMESTAMPTZ NOT NULL,
    source_ref    TEXT NOT NULL,
    chunk_index   INT NOT NULL DEFAULT 0,
    content       TEXT NOT NULL,
    embedding     vector(1536),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_doc_emb_company ON document_embeddings(company_id, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_doc_emb_hnsw    ON document_embeddings USING hnsw (embedding vector_cosine_ops);

-- =============================================================================
-- LAYER B: RESEARCH & CONVICTION GRAPH (ARTEX DUAL-GRAPH PATTERN)
-- =============================================================================

-- Registry of core + sector-conditional specialist desks
CREATE TABLE IF NOT EXISTS desk_registry (
    code            TEXT PRIMARY KEY,       -- e.g. 'technicals', 'options_vol', 'clinical_catalysts', 'bear_critic'
    name            TEXT NOT NULL,
    category        TEXT NOT NULL CHECK (category IN ('price_flow','fundamental_credit','derivatives_macro','domain_conditional','risk_critic','structuring')),
    sector_filter   TEXT[],                 -- NULL = runs on all companies; e.g. ARRAY['Healthcare','Biotechnology']
    model_tier      TEXT NOT NULL DEFAULT 'fast' CHECK (model_tier IN ('fast','reasoning')),
    default_weight  NUMERIC(5,2) NOT NULL DEFAULT 1.00,
    default_ttl_hrs INT NOT NULL DEFAULT 168,
    is_mandatory    BOOLEAN NOT NULL DEFAULT false,
    enabled         BOOLEAN NOT NULL DEFAULT true,
    system_prompt   TEXT,
    allowed_tools   TEXT[] NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS explorations (
    id                 BIGSERIAL PRIMARY KEY,
    company_id         BIGINT REFERENCES companies(id) ON DELETE SET NULL,
    title              TEXT NOT NULL,
    mandate            TEXT NOT NULL,
    trigger_source     TEXT NOT NULL DEFAULT 'tier1_screener', -- 'tier1_screener','catalyst','manual','invalidation'
    status             TEXT NOT NULL DEFAULT 'open'
                       CHECK (status IN ('open','running','paused','settled','archived')),
    round_no           BIGINT NOT NULL DEFAULT 0,
    token_budget       BIGINT NOT NULL DEFAULT 250000,
    tokens_used        BIGINT NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_explorations_company ON explorations(company_id, created_at DESC);
DROP TRIGGER IF EXISTS trg_explorations_upd ON explorations;
CREATE TRIGGER trg_explorations_upd BEFORE UPDATE ON explorations
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Core graph nodes (typed desk routing + temporal decay + cold compaction + claim leases)
CREATE TABLE IF NOT EXISTS exploration_nodes (
    id                BIGSERIAL PRIMARY KEY,
    exploration_id    BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK (kind IN (
                          'begin','mandate','intent','fact','hypothesis','trade_idea','hint','digest'
                      )),
    desk_code         TEXT REFERENCES desk_registry(code), -- routes intents to specialist worker pools
    state             TEXT NOT NULL DEFAULT 'open',
    priority          INT NOT NULL DEFAULT 0,
    payload           JSONB NOT NULL DEFAULT '{}',
    origin            TEXT,                 -- 'planner','desk:options_vol','human','tier1_screener'
    owner             TEXT,                 -- worker slot identifier
    -- Temporal validity (markets decay!)
    as_of_ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until       TIMESTAMPTZ,
    is_stale          BOOLEAN NOT NULL DEFAULT false,
    stale_reason      TEXT,
    -- Anti-hallucination provenance & hypothesis hygiene
    evidence_snapshot_id UUID REFERENCES evidence_snapshots(id) ON DELETE SET NULL,
    verified_provenance  BOOLEAN NOT NULL DEFAULT false,
    -- Cold-graph compaction bookkeeping (ARTEX coldgraph.go pattern)
    content_version   INT NOT NULL DEFAULT 0,
    cold_since_round  BIGINT,
    -- Lease-fenced worker claiming
    last_heartbeat_at TIMESTAMPTZ,
    unclaim_token     TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at      TIMESTAMPTZ,
    CONSTRAINT ck_bfc_node_state CHECK (
        (kind = 'begin'      AND state IN ('open')) OR
        (kind = 'mandate'    AND state IN ('open','met','abandoned')) OR
        (kind = 'intent'     AND state IN ('open','running','paused','done','blocked','exhausted','stopped','deleted')) OR
        (kind = 'fact'       AND state IN ('confirmed','unverified','stale','dismissed')) OR
        (kind = 'hypothesis' AND state IN ('open','closed','reopened')) OR
        (kind = 'trade_idea' AND state IN ('proposed','approved','rejected','expired','executed')) OR
        (kind = 'hint'       AND state IN ('active','consumed')) OR
        (kind = 'digest'     AND state IN ('active','superseded'))
    )
);
-- Fast per-desk worker frontier index!
CREATE INDEX IF NOT EXISTS idx_expnodes_desk_frontier
    ON exploration_nodes(desk_code, priority DESC, id ASC)
    WHERE kind = 'intent' AND state = 'open';
CREATE INDEX IF NOT EXISTS idx_expnodes_exploration ON exploration_nodes(exploration_id, kind);
CREATE INDEX IF NOT EXISTS idx_expnodes_fresh       ON exploration_nodes(kind, valid_until) WHERE NOT is_stale;
DROP TRIGGER IF EXISTS trg_expnodes_upd ON exploration_nodes;
CREATE TRIGGER trg_expnodes_upd BEFORE UPDATE ON exploration_nodes
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TABLE IF NOT EXISTS exploration_edges (
    exploration_id BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
    src_id         BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    dst_id         BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    rel            TEXT NOT NULL CHECK (rel IN ('spawns','derived_from','yields','proves','challenges','covers')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (exploration_id, src_id, rel, dst_id),
    CONSTRAINT ck_bfc_edge_noself CHECK (src_id <> dst_id)
);
CREATE INDEX IF NOT EXISTS idx_expedges_src ON exploration_edges(src_id, rel);
CREATE INDEX IF NOT EXISTS idx_expedges_dst ON exploration_edges(dst_id, rel);

-- Cross-graph anchors linking reasoning nodes to concrete companies/instruments
CREATE TABLE IF NOT EXISTS exploration_anchors (
    node_id        BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    company_id     BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    instrument_id  BIGINT REFERENCES instruments(id) ON DELETE SET NULL,
    PRIMARY KEY (node_id, company_id)
);
CREATE INDEX IF NOT EXISTS idx_anchors_company ON exploration_anchors(company_id);

-- Structured specialist desk verdicts (materialized for <5ms SQL consensus scoring)
CREATE TABLE IF NOT EXISTS desk_verdicts (
    id                   BIGSERIAL PRIMARY KEY,
    exploration_id       BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
    node_id              BIGINT NOT NULL UNIQUE REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    company_id           BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    desk_code            TEXT NOT NULL REFERENCES desk_registry(code),
    stance               SMALLINT NOT NULL CHECK (stance BETWEEN -2 AND 2), -- -2 strong bear .. +2 strong bull
    confidence           NUMERIC(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    horizon_days         INT NOT NULL DEFAULT 30,
    liquidity_ok         BOOLEAN NOT NULL DEFAULT true,
    invalidation_rule    TEXT,
    summary              TEXT NOT NULL,
    evidence_snapshot_id UUID REFERENCES evidence_snapshots(id) ON DELETE SET NULL,
    as_of_ts             TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_until          TIMESTAMPTZ NOT NULL,
    is_stale             BOOLEAN NOT NULL DEFAULT false,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_verdicts_company_desk
    ON desk_verdicts(company_id, desk_code, as_of_ts DESC)
    WHERE NOT is_stale;

-- Immutable tool-call, provenance & token audit log
CREATE TABLE IF NOT EXISTS activity_log (
    id                 BIGSERIAL PRIMARY KEY,
    exploration_id     BIGINT NOT NULL REFERENCES explorations(id) ON DELETE CASCADE,
    node_id            BIGINT REFERENCES exploration_nodes(id) ON DELETE SET NULL,
    desk_code          TEXT,
    kind               TEXT NOT NULL,       -- 'tool_use','tool_result','model_turn','system','error'
    tool_name          TEXT,
    tool_input         JSONB,
    tool_output_sha256 TEXT,
    summary            TEXT,
    input_tokens       INT NOT NULL DEFAULT 0,
    output_tokens      INT NOT NULL DEFAULT 0,
    cache_read_tokens  INT NOT NULL DEFAULT 0,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_activity_exp ON activity_log(exploration_id, id DESC);

-- =============================================================================
-- LAYER C: MULTI-USER PERSONALIZATION, PORTFOLIOS & OPT-IN SHARING (RLS)
-- =============================================================================

CREATE TABLE IF NOT EXISTS users (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    handle        TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    email         TEXT UNIQUE,
    role          TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin','member')),
    is_active     BOOLEAN NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Per-user style filters, sector rules, custom desk weights & alert routing
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id               UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    universe_packs        TEXT[] NOT NULL DEFAULT ARRAY['sp500','nasdaq100','dow30'],
    include_sectors       TEXT[],           -- NULL = all sectors in selected packs
    exclude_sectors       TEXT[] NOT NULL DEFAULT '{}',
    allowed_instruments   TEXT[] NOT NULL DEFAULT ARRAY['equity','call_spread','put_spread'],
    desk_weights          JSONB NOT NULL DEFAULT '{}', -- {"clinical_catalysts": 2.0, "fixed_income": 0.0}
    min_consensus_score   NUMERIC(4,3) NOT NULL DEFAULT 0.650,
    min_desks_reporting   INT NOT NULL DEFAULT 8,
    require_bear_critic   BOOLEAN NOT NULL DEFAULT true,
    min_adv_usd           BIGINT NOT NULL DEFAULT 25000000,
    exclude_binary_days   INT,              -- e.g. 14 = skip binary events within 14 days; NULL = allow
    max_risk_per_trade_pct NUMERIC(5,2) NOT NULL DEFAULT 1.50,
    telegram_chat_id      TEXT,
    sharing_default       TEXT NOT NULL DEFAULT 'private'
                          CHECK (sharing_default IN ('private','trusted_circle','verified_club')),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
DROP TRIGGER IF EXISTS trg_user_profiles_upd ON user_profiles;
CREATE TRIGGER trg_user_profiles_upd BEFORE UPDATE ON user_profiles
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Invite-only Trusted Circles for opt-in portfolio/trade sharing
CREATE TABLE IF NOT EXISTS user_circles (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    owner_id    UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS user_circle_members (
    circle_id   UUID NOT NULL REFERENCES user_circles(id) ON DELETE CASCADE,
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    joined_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (circle_id, user_id)
);

CREATE TABLE IF NOT EXISTS user_portfolios (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name              TEXT NOT NULL,
    is_paper          BOOLEAN NOT NULL DEFAULT true,
    visibility        TEXT NOT NULL DEFAULT 'private'
                      CHECK (visibility IN ('private','trusted_circle','verified_club')),
    shared_circle_id  UUID REFERENCES user_circles(id) ON DELETE SET NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Individual trades (dollar amounts live strictly in private columns; shared views expose % & R only)
CREATE TABLE IF NOT EXISTS user_trades (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    portfolio_id        UUID NOT NULL REFERENCES user_portfolios(id) ON DELETE CASCADE,
    user_id             UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
    trade_idea_node_id  BIGINT REFERENCES exploration_nodes(id) ON DELETE SET NULL,
    structure_kind      TEXT NOT NULL CHECK (structure_kind IN (
                            'equity_long','equity_short','call_spread','put_spread',
                            'long_call','long_put','collar','credit_play','other'
                        )),
    structure_spec      JSONB NOT NULL DEFAULT '{}', -- strikes, expiry, legs
    direction           TEXT NOT NULL CHECK (direction IN ('bullish','bearish','neutral')),
    visibility          TEXT NOT NULL DEFAULT 'private'
                        CHECK (visibility IN ('private','trusted_circle','verified_club')),
    shared_circle_id    UUID REFERENCES user_circles(id) ON DELETE SET NULL,
    -- Shareable conviction & verified performance metrics (no dollar exposure!)
    pct_portfolio_wt    NUMERIC(6,3),
    risk_r_budget       NUMERIC(5,2),
    entry_px            NUMERIC(14,4),
    exit_px             NUMERIC(14,4),
    realized_r          NUMERIC(7,3),
    realized_pct        NUMERIC(8,3),
    -- Strictly private sizing (never exposed in shared views)
    private_notional_usd NUMERIC(16,2),
    entry_snapshot_id   UUID REFERENCES evidence_snapshots(id) ON DELETE SET NULL,
    exit_snapshot_id    UUID REFERENCES evidence_snapshots(id) ON DELETE SET NULL,
    status              TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('planned','open','closed','cancelled')),
    thesis_note         TEXT,
    opened_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at           TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_trades_user_status ON user_trades(user_id, status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_trades_visibility  ON user_trades(visibility, opened_at DESC);

-- Human-in-the-loop approval queue (Web UI + Telegram)
CREATE TABLE IF NOT EXISTS trade_approvals (
    id                  BIGSERIAL PRIMARY KEY,
    user_id             UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    trade_idea_node_id  BIGINT NOT NULL REFERENCES exploration_nodes(id) ON DELETE CASCADE,
    proposed_structure  JSONB NOT NULL,
    decision            TEXT NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','rejected','expired')),
    decided_via         TEXT,               -- 'web_ui','telegram:<id>','system_timeout'
    decision_note       TEXT,
    expires_at          TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '4 hours'),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at          TIMESTAMPTZ
);

-- --- PostgreSQL Row-Level Security (RLS) on User-Owned Tables ---
ALTER TABLE user_profiles   ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_portfolios ENABLE ROW LEVEL SECURITY;
ALTER TABLE user_trades     ENABLE ROW LEVEL SECURITY;
ALTER TABLE trade_approvals ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS p_profiles_self ON user_profiles;
CREATE POLICY p_profiles_self ON user_profiles
    USING (user_id = bfc_current_user_id())
    WITH CHECK (user_id = bfc_current_user_id());

DROP POLICY IF EXISTS p_approvals_self ON trade_approvals;
CREATE POLICY p_approvals_self ON trade_approvals
    USING (user_id = bfc_current_user_id())
    WITH CHECK (user_id = bfc_current_user_id());

DROP POLICY IF EXISTS p_portfolios_access ON user_portfolios;
CREATE POLICY p_portfolios_access ON user_portfolios
    FOR SELECT USING (
        user_id = bfc_current_user_id()
        OR visibility = 'verified_club'
        OR (
            visibility = 'trusted_circle'
            AND EXISTS (
                SELECT 1 FROM user_circle_members m
                WHERE m.circle_id = user_portfolios.shared_circle_id
                  AND m.user_id = bfc_current_user_id()
            )
        )
    );

DROP POLICY IF EXISTS p_portfolios_write ON user_portfolios;
CREATE POLICY p_portfolios_write ON user_portfolios
    FOR ALL USING (user_id = bfc_current_user_id())
    WITH CHECK (user_id = bfc_current_user_id());

DROP POLICY IF EXISTS p_trades_select ON user_trades;
CREATE POLICY p_trades_select ON user_trades
    FOR SELECT USING (
        user_id = bfc_current_user_id()
        OR visibility = 'verified_club'
        OR (
            visibility = 'trusted_circle'
            AND EXISTS (
                SELECT 1 FROM user_circle_members m
                WHERE m.circle_id = user_trades.shared_circle_id
                  AND m.user_id = bfc_current_user_id()
            )
        )
    );

DROP POLICY IF EXISTS p_trades_write ON user_trades;
CREATE POLICY p_trades_write ON user_trades
    FOR ALL USING (user_id = bfc_current_user_id())
    WITH CHECK (user_id = bfc_current_user_id());

-- =============================================================================
-- LAYER D: DETERMINISTIC CONSENSUS VIEWS & WORKER QUEUE FUNCTIONS
-- =============================================================================

-- 1. Latest non-stale, unexpired verdict per (company, desk)
CREATE OR REPLACE VIEW v_latest_fresh_verdicts AS
SELECT DISTINCT ON (v.company_id, v.desk_code)
    v.id,
    v.exploration_id,
    v.node_id,
    v.company_id,
    v.desk_code,
    v.stance,
    v.confidence,
    v.horizon_days,
    v.liquidity_ok,
    v.invalidation_rule,
    v.summary,
    v.evidence_snapshot_id,
    v.as_of_ts,
    v.valid_until
FROM desk_verdicts v
WHERE NOT v.is_stale
  AND v.valid_until > now()
ORDER BY v.company_id, v.desk_code, v.as_of_ts DESC, v.id DESC;

-- 2. Personalized per-user consensus scores (<5ms SQL, $0 extra LLM cost!)
CREATE OR REPLACE VIEW v_user_consensus_signals AS
WITH eligible_companies AS (
    SELECT DISTINCT
        up.user_id,
        c.id AS company_id,
        c.ticker,
        c.name,
        c.sector,
        c.industry,
        c.adv_usd_20d
    FROM user_profiles up
    JOIN universe_pack_members pm ON pm.pack_code = ANY(up.universe_packs)
    JOIN companies c ON c.id = pm.company_id
    WHERE c.is_active
      AND COALESCE(c.adv_usd_20d, 0) >= up.min_adv_usd
      AND (up.include_sectors IS NULL OR c.sector = ANY(up.include_sectors))
      AND NOT (c.sector = ANY(up.exclude_sectors))
      AND (
          up.exclude_binary_days IS NULL
          OR NOT EXISTS (
              SELECT 1 FROM corporate_events ev
              WHERE ev.company_id = c.id
                AND ev.is_binary
                AND ev.event_date BETWEEN CURRENT_DATE AND (CURRENT_DATE + up.exclude_binary_days)
          )
      )
),
scored AS (
    SELECT
        ec.user_id,
        ec.company_id,
        ec.ticker,
        ec.name,
        ec.sector,
        COUNT(*) AS desks_reporting,
        COUNT(*) FILTER (WHERE fv.stance > 0) AS bullish_desks,
        COUNT(*) FILTER (WHERE fv.stance < 0) AS bearish_desks,
        BOOL_AND(fv.liquidity_ok) AS all_liquidity_ok,
        BOOL_OR(fv.desk_code = 'bear_critic') AS has_bear_critic,
        MIN(fv.stance) FILTER (WHERE fv.desk_code = 'bear_critic') AS bear_critic_stance,
        SUM(
            (fv.stance::NUMERIC / 2.0) * fv.confidence *
            COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight)
        ) AS weighted_num,
        NULLIF(SUM(
            COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight)
        ), 0) AS weighted_den,
        MAX(fv.as_of_ts) AS latest_verdict_ts
    FROM eligible_companies ec
    JOIN user_profiles up ON up.user_id = ec.user_id
    JOIN v_latest_fresh_verdicts fv ON fv.company_id = ec.company_id
    JOIN desk_registry dr ON dr.code = fv.desk_code
    WHERE COALESCE((up.desk_weights ->> fv.desk_code)::NUMERIC, dr.default_weight) > 0
    GROUP BY ec.user_id, ec.company_id, ec.ticker, ec.name, ec.sector
)
SELECT
    s.user_id,
    s.company_id,
    s.ticker,
    s.name,
    s.sector,
    s.desks_reporting,
    s.bullish_desks,
    s.bearish_desks,
    ROUND(COALESCE(s.weighted_num / s.weighted_den, 0), 4) AS consensus_score,
    s.all_liquidity_ok,
    s.has_bear_critic,
    s.bear_critic_stance,
    s.latest_verdict_ts,
    (
        s.desks_reporting >= up.min_desks_reporting
        AND s.all_liquidity_ok
        AND (NOT up.require_bear_critic OR s.has_bear_critic)
        AND ABS(COALESCE(s.weighted_num / s.weighted_den, 0)) >= up.min_consensus_score
    ) AS qualifies_for_structuring
FROM scored s
JOIN user_profiles up ON up.user_id = s.user_id;

-- 3. Privacy-safe shared peer trade feed (never exposes private_notional_usd!)
CREATE OR REPLACE VIEW v_shared_peer_trades AS
SELECT
    t.id AS trade_id,
    u.handle AS trader_handle,
    u.display_name AS trader_name,
    c.ticker,
    c.sector,
    t.structure_kind,
    t.structure_spec,
    t.direction,
    t.visibility,
    t.pct_portfolio_wt,
    t.risk_r_budget,
    t.entry_px,
    t.exit_px,
    t.realized_r,
    t.realized_pct,
    t.status,
    t.thesis_note,
    t.entry_snapshot_id,
    t.opened_at,
    t.closed_at
FROM user_trades t
JOIN users u ON u.id = t.user_id
JOIN companies c ON c.id = t.company_id
WHERE t.visibility IN ('trusted_circle','verified_club');

-- 4. Atomic, lease-fenced worker intent claim (per specialist desk!)
CREATE OR REPLACE FUNCTION fn_claim_next_desk_intent(
    p_desk_code TEXT,
    p_worker_id TEXT,
    p_lease_ttl INTERVAL DEFAULT INTERVAL '10 minutes'
) RETURNS TABLE (
    node_id BIGINT,
    exploration_id BIGINT,
    payload JSONB,
    unclaim_token TEXT
) AS $$
DECLARE
    v_token TEXT := encode(gen_random_bytes(16), 'hex');
BEGIN
    RETURN QUERY
    WITH candidate AS (
        SELECT n.id
        FROM exploration_nodes n
        WHERE n.kind = 'intent'
          AND n.desk_code = p_desk_code
          AND (
              n.state = 'open'
              OR (n.state = 'running' AND COALESCE(n.last_heartbeat_at, n.updated_at) < now() - p_lease_ttl)
          )
        ORDER BY n.priority DESC, n.id ASC
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE exploration_nodes n
    SET state = 'running',
        owner = p_worker_id,
        unclaim_token = v_token,
        last_heartbeat_at = now(),
        updated_at = now()
    FROM candidate c
    WHERE n.id = c.id
    RETURNING n.id, n.exploration_id, n.payload, v_token;
END;
$$ LANGUAGE plpgsql;

-- 5. Event-driven invalidation (call on earnings, >3-sigma move, FDA news, downgrade)
CREATE OR REPLACE FUNCTION fn_invalidate_company_verdicts(
    p_company_id BIGINT,
    p_reason TEXT,
    p_desk_codes TEXT[] DEFAULT NULL
) RETURNS INT AS $$
DECLARE
    v_count INT;
BEGIN
    UPDATE desk_verdicts
    SET is_stale = true
    WHERE company_id = p_company_id
      AND NOT is_stale
      AND (p_desk_codes IS NULL OR desk_code = ANY(p_desk_codes));
    GET DIAGNOSTICS v_count = ROW_COUNT;

    UPDATE exploration_nodes n
    SET is_stale = true,
        stale_reason = p_reason,
        state = CASE WHEN n.kind = 'fact' THEN 'stale' ELSE n.state END
    FROM exploration_anchors a
    WHERE a.node_id = n.id
      AND a.company_id = p_company_id
      AND n.kind IN ('fact','hypothesis')
      AND NOT n.is_stale
      AND (p_desk_codes IS NULL OR n.desk_code = ANY(p_desk_codes));

    RETURN v_count;
END;
$$ LANGUAGE plpgsql;

-- Grant permissions to non-superuser application role if present
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'budfox_app') THEN
        GRANT USAGE ON SCHEMA public TO budfox_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO budfox_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO budfox_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO budfox_app;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public
            GRANT USAGE, SELECT ON SEQUENCES TO budfox_app;
    END IF;
END $$;
