-- Migration 12: Self-Improvement Engine v1
-- Adds empirical desk calibration snapshots, closed-loop post-mortem memory,
-- and auditable calibration weight-application history.

CREATE TABLE IF NOT EXISTS desk_calibration_snapshots (
    id                      BIGSERIAL PRIMARY KEY,
    computed_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    desk_code               TEXT NOT NULL REFERENCES desk_registry(code) ON DELETE CASCADE,
    lookback_days           INTEGER NOT NULL DEFAULT 180,
    total_calls             INTEGER NOT NULL DEFAULT 0,
    resolved_count          INTEGER NOT NULL DEFAULT 0,
    hit_rate                NUMERIC(6,4),
    avg_dir_return_pct      NUMERIC(8,3),
    info_coefficient        NUMERIC(6,4),
    brier_score             NUMERIC(6,4),
    avg_stated_conf         NUMERIC(6,4),
    conf_calibration_ratio  NUMERIC(6,4) NOT NULL DEFAULT 1.0000,
    current_weight          NUMERIC(5,2) NOT NULL DEFAULT 1.00,
    suggested_weight        NUMERIC(5,2) NOT NULL DEFAULT 1.00,
    sector_edge_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    status                  TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'applied', 'dismissed'))
);

CREATE INDEX IF NOT EXISTS idx_desk_cal_desk_time
    ON desk_calibration_snapshots (desk_code, computed_at DESC);

CREATE TABLE IF NOT EXISTS desk_postmortems (
    id                      BIGSERIAL PRIMARY KEY,
    desk_code               TEXT NOT NULL REFERENCES desk_registry(code) ON DELETE CASCADE,
    company_id              BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    ticker                  TEXT NOT NULL,
    sector                  TEXT,
    verdict_id              BIGINT REFERENCES desk_verdicts(id) ON DELETE SET NULL,
    trade_position_id       BIGINT REFERENCES model_portfolio_positions(id) ON DELETE SET NULL,
    outcome_kind            TEXT NOT NULL
                            CHECK (outcome_kind IN ('big_miss', 'stop_out', 'big_win', 'catalyst_flip')),
    original_stance         SMALLINT,
    original_confidence     NUMERIC(4,3),
    entry_price             NUMERIC(14,4),
    mark_price              NUMERIC(14,4),
    realized_dir_return_pct NUMERIC(8,3),
    root_cause              TEXT NOT NULL,
    lesson_rule             TEXT NOT NULL,
    model_used              TEXT NOT NULL DEFAULT 'deterministic',
    is_active               BOOLEAN NOT NULL DEFAULT TRUE,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_postmortem_verdict
    ON desk_postmortems (verdict_id) WHERE verdict_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_postmortem_position
    ON desk_postmortems (trade_position_id) WHERE trade_position_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_postmortem_desk_sector
    ON desk_postmortems (desk_code, sector, created_at DESC) WHERE is_active;

CREATE TABLE IF NOT EXISTS calibration_runs (
    id              BIGSERIAL PRIMARY KEY,
    applied_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor           TEXT NOT NULL DEFAULT 'system',
    min_resolved    INTEGER NOT NULL DEFAULT 20,
    changes_json    JSONB NOT NULL DEFAULT '[]'::jsonb
);
