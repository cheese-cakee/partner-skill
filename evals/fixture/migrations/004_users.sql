-- Schema for billing service
CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY UNIQUE,
    customer_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS legacy_invoices (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL
);
