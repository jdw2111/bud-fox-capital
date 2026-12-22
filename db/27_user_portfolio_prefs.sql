-- Per-user portfolio preferences for the My Book Portfolio Co-Pilot & Rebalance Advisor
ALTER TABLE user_profiles
    ADD COLUMN IF NOT EXISTS portfolio_prefs JSONB NOT NULL DEFAULT '{}'::jsonb;
