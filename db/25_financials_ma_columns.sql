-- Add Goodwill and Cash Paid for Acquisitions columns to company_financials
-- to quantify organic vs. inorganic (M&A-driven) revenue growth directly from SEC XBRL.

ALTER TABLE company_financials
    ADD COLUMN IF NOT EXISTS goodwill_usd NUMERIC(20, 2),
    ADD COLUMN IF NOT EXISTS acquisitions_cash_usd NUMERIC(20, 2);
