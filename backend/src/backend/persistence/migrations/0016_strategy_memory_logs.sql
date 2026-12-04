-- Rolling strategy review memory (Spec §5.2).

CREATE TABLE IF NOT EXISTS strategy_memory_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  plan_id TEXT,
  event_type TEXT NOT NULL,
  summary TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_memory_logs_lookup
  ON strategy_memory_logs(account_id, symbol, created_at DESC);
