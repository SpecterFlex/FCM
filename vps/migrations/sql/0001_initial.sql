-- 0001: base schema, reference data and placeholder prices.
-- All money amounts are integers in cents (bigint), all times are timestamptz.
-- Tier isolation is enforced by composite foreign keys, not only by code.

CREATE TABLE invites (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code_hash text NOT NULL UNIQUE,
    note text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    used_by uuid
);

CREATE TABLE servers (
    id uuid PRIMARY KEY,
    name text NOT NULL,
    tier text NOT NULL CHECK (tier IN ('easy', 'normal', 'hard')),
    status text NOT NULL CHECK (status IN ('pending', 'active', 'suspended', 'inactive', 'archived')),
    suspend_reason text,
    key_hash text,
    game_version text NOT NULL DEFAULT '',
    mod_version text NOT NULL DEFAULT '',
    save_uid text NOT NULL DEFAULT '',
    op_counter bigint NOT NULL DEFAULT 0,
    reported_save_uid text,
    reported_op_counter bigint,
    last_heartbeat timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    approved_at timestamptz,
    UNIQUE (id, tier)
);

CREATE TABLE farms (
    id bigserial PRIMARY KEY,
    server_id uuid NOT NULL REFERENCES servers (id),
    tier text NOT NULL,
    game_farm_id integer NOT NULL,
    name text NOT NULL,
    exports text[] NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (server_id, game_farm_id),
    UNIQUE (id, tier),
    FOREIGN KEY (server_id, tier) REFERENCES servers (id, tier)
);

CREATE TABLE commodities (
    sku text PRIMARY KEY,
    name text NOT NULL,
    unit text NOT NULL CHECK (unit IN ('L', 'pcs')),
    min_lot integer NOT NULL,
    min_buy integer NOT NULL
);

INSERT INTO commodities (sku, name, unit, min_lot, min_buy) VALUES
    ('wheat', 'Пшеница', 'L', 500, 100),
    ('barley', 'Ячмень', 'L', 500, 100),
    ('canola', 'Рапс', 'L', 500, 100),
    ('corn', 'Кукуруза', 'L', 500, 100),
    ('soybean', 'Соя', 'L', 500, 100),
    ('sunflower', 'Подсолнечник', 'L', 500, 100),
    ('potato', 'Картофель', 'L', 500, 100),
    ('sugarbeet', 'Сахарная свёкла', 'L', 500, 100),
    ('bale_hay_round', 'Рулон сена', 'pcs', 1, 1),
    ('bale_straw_round', 'Рулон соломы', 'pcs', 1, 1);

CREATE TABLE commodity_prices (
    sku text NOT NULL REFERENCES commodities (sku),
    tier text NOT NULL CHECK (tier IN ('easy', 'normal', 'hard')),
    ref_price_c bigint NOT NULL CHECK (ref_price_c > 0),
    corridor_pct integer NOT NULL DEFAULT 30 CHECK (corridor_pct BETWEEN 1 AND 100),
    PRIMARY KEY (sku, tier)
);

-- Placeholder reference prices (cents per unit), identical for every tier.
-- The administrator replaces them with real values; they are not applied automatically.
INSERT INTO commodity_prices (sku, tier, ref_price_c, corridor_pct) VALUES
    ('wheat', 'easy', 40, 30),
    ('wheat', 'normal', 40, 30),
    ('wheat', 'hard', 40, 30),
    ('barley', 'easy', 38, 30),
    ('barley', 'normal', 38, 30),
    ('barley', 'hard', 38, 30),
    ('canola', 'easy', 85, 30),
    ('canola', 'normal', 85, 30),
    ('canola', 'hard', 85, 30),
    ('corn', 'easy', 40, 30),
    ('corn', 'normal', 40, 30),
    ('corn', 'hard', 40, 30),
    ('soybean', 'easy', 75, 30),
    ('soybean', 'normal', 75, 30),
    ('soybean', 'hard', 75, 30),
    ('sunflower', 'easy', 70, 30),
    ('sunflower', 'normal', 70, 30),
    ('sunflower', 'hard', 70, 30),
    ('potato', 'easy', 30, 30),
    ('potato', 'normal', 30, 30),
    ('potato', 'hard', 30, 30),
    ('sugarbeet', 'easy', 12, 30),
    ('sugarbeet', 'normal', 12, 30),
    ('sugarbeet', 'hard', 12, 30),
    ('bale_hay_round', 'easy', 5000, 30),
    ('bale_hay_round', 'normal', 5000, 30),
    ('bale_hay_round', 'hard', 5000, 30),
    ('bale_straw_round', 'easy', 4000, 30),
    ('bale_straw_round', 'normal', 4000, 30),
    ('bale_straw_round', 'hard', 4000, 30);

CREATE TABLE lots (
    id bigserial PRIMARY KEY,
    seller_farm_id bigint NOT NULL,
    tier text NOT NULL,
    sku text NOT NULL REFERENCES commodities (sku),
    price_c bigint NOT NULL CHECK (price_c > 0),
    qty_total bigint NOT NULL CHECK (qty_total > 0),
    qty_available bigint NOT NULL DEFAULT 0 CHECK (qty_available >= 0),
    qty_reserved bigint NOT NULL DEFAULT 0 CHECK (qty_reserved >= 0),
    qty_sold bigint NOT NULL DEFAULT 0 CHECK (qty_sold >= 0),
    qty_returned bigint NOT NULL DEFAULT 0 CHECK (qty_returned >= 0),
    status text NOT NULL CONSTRAINT lots_status_chk CHECK (status IN ('active', 'sold', 'cancelled')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, tier),
    FOREIGN KEY (seller_farm_id, tier) REFERENCES farms (id, tier),
    CHECK (qty_total = qty_available + qty_reserved + qty_sold + qty_returned)
);

CREATE INDEX lots_market_idx ON lots (tier, status);

CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    lot_id bigint NOT NULL,
    tier text NOT NULL,
    buyer_farm_id bigint NOT NULL,
    seller_farm_id bigint NOT NULL,
    sku text NOT NULL REFERENCES commodities (sku),
    qty bigint NOT NULL CHECK (qty > 0),
    price_c bigint NOT NULL CHECK (price_c > 0),
    total_c bigint NOT NULL CHECK (total_c > 0),
    fee_c bigint NOT NULL CHECK (fee_c >= 0),
    status text NOT NULL CHECK (status IN ('reserved', 'completed', 'rejected', 'expired', 'refunded')),
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    completed_at timestamptz,
    FOREIGN KEY (lot_id, tier) REFERENCES lots (id, tier),
    FOREIGN KEY (buyer_farm_id, tier) REFERENCES farms (id, tier),
    FOREIGN KEY (seller_farm_id, tier) REFERENCES farms (id, tier),
    CHECK (buyer_farm_id <> seller_farm_id)
);

CREATE INDEX orders_buyer_created_idx ON orders (buyer_farm_id, created_at);
CREATE INDEX orders_lot_status_idx ON orders (lot_id, status);

-- Double-entry money ledger. Accounts: farm:<id>, escrow, burn, treasury.
-- Entries of one posting (one txn_id) always sum to zero.
CREATE TABLE ledger (
    id bigserial PRIMARY KEY,
    txn_id uuid NOT NULL,
    account text NOT NULL,
    amount_c bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('debit', 'settle', 'refund', 'fee_debit', 'placement_fee', 'fee_refund', 'sink_archived')),
    order_id bigint,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ledger_txn_idx ON ledger (txn_id);
CREATE INDEX ledger_account_idx ON ledger (account);

-- Commands are the only way to change money on a game server.
CREATE TABLE commands (
    id bigserial PRIMARY KEY,
    server_id uuid NOT NULL REFERENCES servers (id),
    farm_id bigint NOT NULL REFERENCES farms (id),
    kind text NOT NULL CHECK (kind IN ('debit', 'credit')),
    amount_c bigint NOT NULL CHECK (amount_c > 0),
    order_id bigint,
    memo text NOT NULL DEFAULT '',
    status text NOT NULL CHECK (status IN ('pending', 'sent', 'acked', 'failed', 'expired', 'cancelled')),
    attempts integer NOT NULL DEFAULT 0,
    ok boolean,
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz,
    sent_at timestamptz,
    acked_at timestamptz
);

CREATE INDEX commands_queue_idx ON commands (server_id, status, id);

-- Receiving cells: bought and returned goods waiting for the farm to load them.
CREATE TABLE pickups (
    farm_id bigint NOT NULL REFERENCES farms (id),
    sku text NOT NULL REFERENCES commodities (sku),
    qty bigint NOT NULL DEFAULT 0 CHECK (qty >= 0),
    PRIMARY KEY (farm_id, sku)
);

-- Idempotency basis for events and orders: (server_id, op_id).
CREATE TABLE processed_ops (
    server_id uuid NOT NULL,
    op_id text NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (server_id, op_id)
);