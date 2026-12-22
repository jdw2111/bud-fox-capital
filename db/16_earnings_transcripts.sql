-- Migration 16: Earnings Call Transcripts Warehouse (Up to 10 Years + Tone & Guidance Analytics)

CREATE TABLE IF NOT EXISTS earnings_transcripts (
    id                      BIGSERIAL PRIMARY KEY,
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker                  TEXT NOT NULL,
    fiscal_year             INTEGER NOT NULL,
    fiscal_quarter          SMALLINT NOT NULL CHECK (fiscal_quarter BETWEEN 1 AND 4),
    report_date             DATE,
    speaker_count           INTEGER NOT NULL DEFAULT 0,
    char_count              INTEGER NOT NULL DEFAULT 0,
    tone_score              NUMERIC(6,2) NOT NULL DEFAULT 0,
    guidance_raised_flag    BOOLEAN NOT NULL DEFAULT FALSE,
    uncertainty_hits        INTEGER NOT NULL DEFAULT 0,
    key_quotes_json         JSONB NOT NULL DEFAULT '[]'::jsonb,
    transcript_text         TEXT NOT NULL,
    source                  TEXT NOT NULL DEFAULT 'defeatbeta_hf',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (company_id, fiscal_year, fiscal_quarter)
);

CREATE INDEX IF NOT EXISTS idx_transcripts_company_period
    ON earnings_transcripts (company_id, fiscal_year DESC, fiscal_quarter DESC);

CREATE INDEX IF NOT EXISTS idx_transcripts_date_tone
    ON earnings_transcripts (report_date DESC NULLS LAST, tone_score DESC);
