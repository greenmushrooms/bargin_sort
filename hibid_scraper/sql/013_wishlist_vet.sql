-- Wishlist vetting (notify.py vet_matches): every match the local model judged
-- is recorded here, sent or not, so a skipped lot is not re-judged each
-- morning. verdict: 'sent' (model kept it), 'sent_unvetted' (model did not
-- answer in time), 'skipped' (model said junk or poor value).
ALTER TABLE raw.wishlist_alerts
    ADD COLUMN IF NOT EXISTS verdict       TEXT NOT NULL DEFAULT 'sent',
    ADD COLUMN IF NOT EXISTS reason        TEXT,
    ADD COLUMN IF NOT EXISTS est_value_cad NUMERIC;
