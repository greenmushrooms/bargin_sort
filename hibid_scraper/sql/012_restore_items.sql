-- Habitat ReStore GTA online-shop items seen by restore.py.
--
-- Unlike the auction landing tables this is not append-only. A ReStore listing
-- is a fixed-price item that sits there until someone buys it, so the useful
-- facts are "when did I first see it" and "is it still there", not one row per
-- scrape. One row per product handle, upserted on every run.
--
-- Operational state, like raw.wishlist_alerts: it records what the watcher saw
-- and said, and is rebuildable by waiting a few runs. No foreign keys.
--
-- notified_at is written only after Telegram confirms the send, for the same
-- reason as raw.wishlist_alerts: recording on attempt would let one failed
-- request silence an item permanently.

CREATE TABLE IF NOT EXISTS raw.restore_items (
    handle        TEXT         PRIMARY KEY,
    title         TEXT         NOT NULL,
    store         TEXT,
    price_cad     NUMERIC,
    product_type  TEXT,
    tags          TEXT[],
    image_url     TEXT,
    url           TEXT         NOT NULL,
    -- What kind of hit it was: 'brand' (Crate & Barrel family) or
    -- 'night_table'. NULL means stored but not something the watcher alerts on.
    watch         TEXT,
    first_seen_at TIMESTAMPTZ  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at  TIMESTAMPTZ  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    notified_at   TIMESTAMPTZ
);

COMMENT ON TABLE raw.restore_items IS
    'Habitat ReStore GTA shop items found by search. One row per product, '
    'upserted each run; notified_at is set only after the Telegram send.';

COMMENT ON COLUMN raw.restore_items.store IS
    'Shopify vendor field, which ReStore uses for the store (Etobicoke, '
    'East York, North York, Oshawa, ...).';

CREATE INDEX IF NOT EXISTS restore_items_unnotified_idx
    ON raw.restore_items (first_seen_at)
    WHERE watch IS NOT NULL AND notified_at IS NULL;
