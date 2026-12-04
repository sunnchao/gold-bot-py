-- Dual-layer canonical bar cache keys bars by integer epoch seconds
-- (backend.persistence.strategy_support.normalize_bar_time).
-- The legacy 0016 table stored bar_time as TEXT plus a bar_time_ms companion,
-- which makes every upsert from the EA fail on PostgreSQL:
--   invalid input for query argument $4: ... (expected str, got int)
-- Rebuild the cache portably (SQLite + PostgreSQL) while preserving rows.
-- Prices use DOUBLE PRECISION: SQLite maps it to REAL affinity, PostgreSQL keeps
-- float8 precision (REAL would silently degrade gold prices to float4).

CREATE TABLE IF NOT EXISTS market_bars_v2 (
  account_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  bar_time INTEGER NOT NULL,
  open DOUBLE PRECISION NOT NULL DEFAULT 0,
  high DOUBLE PRECISION NOT NULL DEFAULT 0,
  low DOUBLE PRECISION NOT NULL DEFAULT 0,
  close DOUBLE PRECISION NOT NULL DEFAULT 0,
  volume INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (account_id, symbol, timeframe, bar_time)
);

INSERT INTO market_bars_v2
  (account_id, symbol, timeframe, bar_time, open, high, low, close, volume, payload_json, updated_at)
SELECT
  account_id,
  symbol,
  timeframe,
  CAST(bar_time AS INTEGER),
  COALESCE(open, 0),
  COALESCE(high, 0),
  COALESCE(low, 0),
  COALESCE(close, 0),
  COALESCE(volume, 0),
  COALESCE(payload_json, '{}'),
  updated_at
FROM market_bars;

DROP TABLE market_bars;

ALTER TABLE market_bars_v2 RENAME TO market_bars;

CREATE INDEX IF NOT EXISTS idx_market_bars_lookup
  ON market_bars(account_id, symbol, timeframe, bar_time DESC);