-- ============================================================================
-- Migration 11: Immutable Audit Log for Read-Only Stdio-over-SSH MCP Server
-- ============================================================================

CREATE TABLE IF NOT EXISTS mcp_audit_log (
    id             BIGSERIAL PRIMARY KEY,
    transport      TEXT NOT NULL DEFAULT 'stdio_ssh',
    user_handle    TEXT NOT NULL,
    tool_name      TEXT NOT NULL,
    args_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    status         TEXT NOT NULL CHECK (status IN ('ok', 'error', 'denied')),
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    error_message  TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_mcp_audit_created ON mcp_audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mcp_audit_user ON mcp_audit_log(user_handle, created_at DESC);
