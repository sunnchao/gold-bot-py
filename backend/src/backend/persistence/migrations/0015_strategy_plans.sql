-- Strategy plans (Spec §5.1): the sole structural/price ground truth for the patrol layer.
-- Single-active enforced via partial unique index.

CREATE TABLE IF NOT EXISTS strategy_plans (
  plan_id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  symbol TEXT NOT NULL,
  timeframe TEXT NOT NULL,
  bar_time INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  bias TEXT NOT NULL,
  confidence INTEGER NOT NULL DEFAULT 0,
  entry_zone_low REAL NOT NULL DEFAULT 0,
  entry_zone_high REAL NOT NULL DEFAULT 0,
  allowed_order_types TEXT NOT NULL DEFAULT '[]',
  stop_loss REAL,
  take_profit_1 REAL,
  take_profit_2 REAL,
  invalidation_price REAL,
  sl_basis TEXT NOT NULL DEFAULT '',
  tp_basis TEXT NOT NULL DEFAULT '',
  max_orders INTEGER NOT NULL DEFAULT 1,
  orders_placed INTEGER NOT NULL DEFAULT 0,
  active_tickets TEXT NOT NULL DEFAULT '[]',
  expires_at INTEGER NOT NULL DEFAULT 0,
  plan_payload_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_plans_single_active
  ON strategy_plans(account_id, symbol)
  WHERE status IN ('active', 'refreshing');
