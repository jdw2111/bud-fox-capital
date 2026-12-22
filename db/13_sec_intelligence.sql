-- Migration 13: SEC Filing QoQ "Lazy Prices" Diffs, Dilution Feed & Hybrid Search Index

CREATE TABLE IF NOT EXISTS sec_filing_diffs (
    id                  BIGSERIAL PRIMARY KEY,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    new_filing_id       BIGINT NOT NULL UNIQUE REFERENCES sec_filings(id) ON DELETE CASCADE,
    prev_filing_id      BIGINT NOT NULL REFERENCES sec_filings(id) ON DELETE CASCADE,
    form_type           TEXT NOT NULL,
    new_filing_date     DATE NOT NULL,
    prev_filing_date    DATE NOT NULL,
    jaccard_similarity  NUMERIC(6,4) NOT NULL,
    cosine_similarity   NUMERIC(6,4) NOT NULL,
    novelty_score       NUMERIC(6,2) NOT NULL,
    risk_word_delta     INTEGER NOT NULL DEFAULT 0,
    dilution_flag       BOOLEAN NOT NULL DEFAULT FALSE,
    added_excerpts      JSONB NOT NULL DEFAULT '[]'::jsonb,
    computed_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sec_diffs_company_date
    ON sec_filing_diffs (company_id, new_filing_date DESC);

CREATE INDEX IF NOT EXISTS idx_sec_diffs_novelty
    ON sec_filing_diffs (novelty_score DESC, new_filing_date DESC);

CREATE TABLE IF NOT EXISTS sec_dilution_filings (
    id                  BIGSERIAL PRIMARY KEY,
    company_id          BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    filing_id           BIGINT NOT NULL UNIQUE REFERENCES sec_filings(id) ON DELETE CASCADE,
    form_type           TEXT NOT NULL,
    filing_date         DATE NOT NULL,
    offering_usd        NUMERIC(16,2),
    is_atm_program      BOOLEAN NOT NULL DEFAULT FALSE,
    is_shelf_reg        BOOLEAN NOT NULL DEFAULT FALSE,
    is_earnings_8k      BOOLEAN NOT NULL DEFAULT FALSE,
    headline_summary    TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sec_dilution_company_date
    ON sec_dilution_filings (company_id, filing_date DESC);

-- Full-text GIN index on document_embeddings for hybrid (vector + keyword) search
CREATE INDEX IF NOT EXISTS idx_doc_emb_fts
    ON document_embeddings USING GIN (to_tsvector('english', content));

CREATE UNIQUE INDEX IF NOT EXISTS uq_doc_emb_source_chunk
    ON document_embeddings (company_id, source_ref, chunk_index);
