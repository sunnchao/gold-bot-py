-- Migration 0020: Dual-layer position lifecycle attribution, memory dedupe, reasoning traces, and macro blackouts

ALTER TABLE closed_trades ADD COLUMN position_id BIGINT NOT NULL DEFAULT 0;
ALTER TABLE closed_trades ADD COLUMN plan_id TEXT;
ALTER TABLE closed_trades ADD COLUMN comment TEXT NOT NULL DEFAULT '';

ALTER TABLE strategy_memory_logs ADD COLUMN dedupe_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_memory_logs_dedupe
  ON strategy_memory_logs(account_id, dedupe_key)
  WHERE dedupe_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS strategic_run_traces (
  run_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  bar_time BIGINT NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  plan_id TEXT,
  reasoning TEXT NOT NULL DEFAULT '',
  tool_calls_json TEXT NOT NULL DEFAULT '[]',
  skills_used_json TEXT NOT NULL DEFAULT '[]',
  usage_json TEXT NOT NULL DEFAULT '{}',
  duration_ms INTEGER NOT NULL DEFAULT 0,
  error_text TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_strategic_run_traces_lookup
  ON strategic_run_traces(account_id, symbol, created_at DESC);

CREATE TABLE IF NOT EXISTS macro_event_blackouts (
  event_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  currency TEXT NOT NULL DEFAULT 'USD',
  severity TEXT NOT NULL DEFAULT 'CRITICAL',
  starts_at BIGINT NOT NULL,
  ends_at BIGINT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_macro_event_blackouts_window
  ON macro_event_blackouts(ends_at DESC);
