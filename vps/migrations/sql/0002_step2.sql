-- 0002: runtime settings, price index, price reports, admin log,
-- the pending_fee lot status and the commands.lot_id column.

CREATE TABLE settings (
    key text PRIMARY KEY,
    value text NOT NULL
);

CREATE TABLE price_index (
    sku text NOT NULL REFERENCES commodities (sku),
    tier text NOT NULL,
    index_price_c bigint NOT NULL CHECK (index_price_c > 0),
    n_deals integer NOT NULL CHECK (n_deals >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sku, tier)
);

-- In-game prices reported by mods; used by the administrator only.
CREATE TABLE price_reports (
    server_id uuid NOT NULL,
    sku text NOT NULL REFERENCES commodities (sku),
    price_c bigint NOT NULL CHECK (price_c > 0),
    reported_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (server_id, sku)
);

CREATE TABLE admin_log (
    id bigserial PRIMARY KEY,
    at timestamptz NOT NULL DEFAULT now(),
    action text NOT NULL,
    detail text NOT NULL DEFAULT ''
);

ALTER TABLE lots DROP CONSTRAINT lots_status_chk;
ALTER TABLE lots ADD CONSTRAINT lots_status_chk CHECK (status IN ('pending_fee', 'active', 'sold', 'cancelled'));

ALTER TABLE commands ADD COLUMN lot_id bigint;