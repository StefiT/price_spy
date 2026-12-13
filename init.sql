CREATE TABLE IF NOT EXISTS tracked_products (
    id SERIAL PRIMARY KEY,
    label VARCHAR(255) NOT NULL,
    url TEXT UNIQUE NOT NULL,
    is_competitor BOOLEAN DEFAULT TRUE,
    active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id SERIAL PRIMARY KEY,
    product_id INTEGER REFERENCES tracked_products(id) ON DELETE CASCADE,
    extracted_name TEXT,
    price NUMERIC(12, 2),
    currency VARCHAR(10) DEFAULT 'RON',
    in_stock BOOLEAN,
    raw_availability VARCHAR(100),
    recorded_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_snapshots_product_time
ON price_snapshots(product_id, recorded_at DESC);