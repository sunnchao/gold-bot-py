-- Normalized rolling K-line cache (Spec §3.2): near-7-days ∪ last-1000-bars retention.
-- SQLite-compatible types (REAL for doubles).

CREATE TABLE IF NOT EXISTS market_bars (
  account_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  bar_time INTEGER NOT NULL,
  open REAL NOT NULL DEFAULT 0,
  high REAL NOT NULL DEFAULT 0,
  low REAL NOT NULL DEFAULT 0,
  close REAL NOT NULL DEFAULT 0,
  volume INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (account_id, symbol, timeframe, bar_time)
);

CREATE INDEX IF NOT EXISTS idx_market_bars_lookup
  ON market_bars(account_id, symbol, timeframe, bar_time DESC);
