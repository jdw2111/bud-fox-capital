-- 32_thesis_drift_revocation.sql
-- Lightweight Baseline-Diff Re-Assessment (NEW / RESOLVED / UNCHANGED / REGRESSED / INCOMPLETE)
-- & Transitive Fact Revocation for material SEC filings (8-K, 10-Q, 10-K, S-3, 424B5).

CREATE TABLE IF NOT EXISTS premise_revocations (
    id BIGSERIAL PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'sec_filing',  -- sec_filing | earnings | manual
    form_type TEXT,
    accession_number TEXT,
    event_date DATE NOT NULL DEFAULT CURRENT_DATE,
    severity TEXT NOT NULL DEFAULT 'material',       -- critical | material | watch
    reason TEXT NOT NULL,
    revoked_desks TEXT[] NOT NULL DEFAULT '{}',
    verdicts_invalidated INTEGER NOT NULL DEFAULT 0,
    exploration_id BIGINT,
    status TEXT NOT NULL DEFAULT 'reunderwriting',   -- reunderwriting | resolved
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_premise_revocations_company_adsh
    ON premise_revocations (company_id, accession_number)
    WHERE accession_number IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_premise_revocations_active
    ON premise_revocations (company_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS thesis_baseline_snapshots (
    id BIGSERIAL PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    snapshot_kind TEXT NOT NULL DEFAULT 'sweep',     -- sweep | trade_entry
    ref_id TEXT,
    consensus_score NUMERIC(6,4),
    desks_reporting INTEGER NOT NULL DEFAULT 0,
    bullish_desks INTEGER NOT NULL DEFAULT 0,
    bearish_desks INTEGER NOT NULL DEFAULT 0,
    bear_critic_stance SMALLINT,
    desk_stances_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk_flags_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    coverage_complete BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_thesis_baseline_company_kind_ts
    ON thesis_baseline_snapshots (company_id, snapshot_kind, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_thesis_baseline_ref
    ON thesis_baseline_snapshots (snapshot_kind, ref_id)
    WHERE ref_id IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bfc_app') THEN
        GRANT SELECT, INSERT, UPDATE ON premise_revocations TO bfc_app;
        GRANT USAGE, SELECT ON SEQUENCE premise_revocations_id_seq TO bfc_app;
        GRANT SELECT, INSERT, UPDATE ON thesis_baseline_snapshots TO bfc_app;
        GRANT USAGE, SELECT ON SEQUENCE thesis_baseline_snapshots_id_seq TO bfc_app;
    END IF;
END $$;
