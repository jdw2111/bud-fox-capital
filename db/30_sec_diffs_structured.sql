-- Structured Section-Level SEC Filing Redline Diffs (Risk Factors & MD&A Deltas)
ALTER TABLE sec_filing_diffs
    ADD COLUMN IF NOT EXISTS risk_factors_novelty NUMERIC(5,2),
    ADD COLUMN IF NOT EXISTS mda_novelty NUMERIC(5,2),
    ADD COLUMN IF NOT EXISTS risk_term_deltas JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS section_diffs JSONB NOT NULL DEFAULT '{}'::jsonb;
