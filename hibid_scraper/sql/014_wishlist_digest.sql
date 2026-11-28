-- Wishlist digest page (board server /today): keep the model's 1-10 score and
-- the lot's photo with each judged lot, so the page can rank picks and show
-- them without re-asking the model or re-scraping.
ALTER TABLE raw.wishlist_alerts
    ADD COLUMN IF NOT EXISTS score     INTEGER,
    ADD COLUMN IF NOT EXISTS image_url TEXT;
