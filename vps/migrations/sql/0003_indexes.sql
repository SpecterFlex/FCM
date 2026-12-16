-- 0003: indexes added by the DB-layer review round (branch review-hardening,
-- finding m1). Each index backs a query that previously scanned the whole
-- table on every sweep pass or admin/agent request:
--   1. orders (expires_at) WHERE status = 'reserved'  - sweep step 1
--      (expired-order candidates)
--   2. commands (order_id)                            - sweep step 1
--      (per-order pending/sent command lookups)
--   3. lots (id) WHERE status = 'pending_fee'         - sweep step 2
--      (unpaid pending_fee lot candidates)
--   4. commands (lot_id)                              - sweep step 2
--      (per-lot placement-fee debit lookup)
--   5. commands (server_id) WHERE status IN ('pending', 'sent')
--                                                     - sweep step 3 and
--      fetch_commands; commands_queue_idx is
--      server_id-leading but status-blind, and archived servers accumulate
--   6. lots (seller_farm_id)                          - active-lot count in
--      _do_export and the admin server list
--   7. orders (tier, completed_at) WHERE status = 'completed'
--                                                     - price index recompute
--      and admin completed-deals queries
-- Plain CREATE INDEX IF NOT EXISTS: migrations run inside the alembic
-- transaction, so CONCURRENTLY is not usable here.

CREATE INDEX IF NOT EXISTS orders_reserved_expiry_idx ON orders (expires_at) WHERE status = 'reserved';

CREATE INDEX IF NOT EXISTS commands_order_idx ON commands (order_id);

CREATE INDEX IF NOT EXISTS lots_pending_fee_idx ON lots (id) WHERE status = 'pending_fee';

CREATE INDEX IF NOT EXISTS commands_lot_idx ON commands (lot_id);

CREATE INDEX IF NOT EXISTS commands_active_queue_idx ON commands (server_id) WHERE status IN ('pending', 'sent');

CREATE INDEX IF NOT EXISTS lots_seller_farm_idx ON lots (seller_farm_id);

CREATE INDEX IF NOT EXISTS orders_completed_idx ON orders (tier, completed_at) WHERE status = 'completed';
