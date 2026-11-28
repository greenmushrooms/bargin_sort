{{
    config(
        materialized='incremental',
        unique_key='sys_run_name',
        incremental_strategy='delete+insert',
    )
}}

-- One row per lot per scrape run: raw JSONB pulled apart into typed columns.
--
-- Incremental on sys_run_name, in three modes:
--   * `--vars '{target_run: <name>}'` processes exactly that run. The scrape
--     flow passes the job id it just finished, so a transform costs one run's
--     worth of work no matter how much history raw holds.
--   * no var: picks up every run not already here (catch-up after a failure).
--   * `--full-refresh`: replays all of raw from scratch.
--
-- delete+insert on sys_run_name makes all three idempotent — re-running a job
-- id replaces its slice rather than duplicating it.
--
-- Only completed runs are admitted. A run that died mid-flight left a partial
-- slice of a catalogue behind, and letting that into silver would look like
-- lots genuinely disappearing.

{% set target_run = var('target_run', none) %}

with completed_runs as (

    select sys_run_name, zip_code, radius_miles
    from {{ source('raw', 'scrape_runs') }} sr
    where source = 'hibid'
      and status = 'completed'
    {% if target_run %}
      and sys_run_name = {{ dbt.string_literal(target_run) }}
    {% elif is_incremental() %}
      -- Catch-up: runs not yet in silver. Decided here, on the few thousand
      -- run rows, and with NOT EXISTS: the old `r.sys_run_name not in (select
      -- sys_run_name from this)` over every raw row could not become an
      -- anti-join (NOT IN's null semantics), outgrew work_mem as silver grew,
      -- and fell back to a per-row scan that ran 12 h on 2026-11-21 while
      -- holding locks that hung every later scrape.
      and not exists (
          select 1 from {{ this }} t
          where t.sys_run_name = sr.sys_run_name
      )
    {% endif %}

),

source as (

    -- Scrape parameters come from the run, not from every row.
    select r.*, c.zip_code, c.radius_miles
    from {{ source('raw', 'hibid') }} r
    inner join completed_runs c on c.sys_run_name = r.sys_run_name

),

search_results as (

    -- Rows scraped before the extractor was restricted to lotSearch results
    -- include featured and related lots from other auctions. They carry a stub
    -- auction with no id and no location, so they can never be placed in a
    -- radius. They are inventory from somewhere else entirely, not near-misses.
    -- Bronze keeps them; silver is the layer that conforms to "what we searched".
    select *
    from source
    where raw_json -> 'auction_data' ->> 'id' is not null

),

renamed as (

    select
        'hibid'::varchar                                as source,
        item_id,
        sys_run_name,
        scraped_at,
        zip_code                                        as search_zip_code,
        radius_miles                                    as search_radius_miles,
        category                                        as search_category,

        (raw_json ->> 'id')::bigint                     as lot_id,
        raw_json ->> 'itemId'                           as hibid_item_id,
        raw_json ->> 'lotNumber'                        as lot_number,
        raw_json ->> 'lead'                             as title,
        raw_json ->> 'description'                      as description,

        -- `bidAmount` on the Lot object is a fixed 123.45 placeholder on both
        -- the search endpoint and the lot page. The live figures are on the
        -- inline lotState, which is what anything price-related must use.
        {{ safe_numeric("raw_json -> 'lotState' ->> 'highBid'") }}  as high_bid,
        {{ safe_numeric("raw_json -> 'lotState' ->> 'minBid'") }}   as min_bid,
        {{ safe_numeric("raw_json -> 'lotState' ->> 'buyNow'") }}   as buy_now,
        {{ safe_int("raw_json -> 'lotState' ->> 'bidCount'") }}     as bid_count,
        raw_json -> 'lotState' ->> 'status'                        as lot_status,
        (raw_json -> 'lotState' ->> 'isClosed')::boolean           as is_closed,
        raw_json -> 'lotState' ->> 'timeLeft'                      as time_left,
        {{ safe_numeric("raw_json -> 'lotState' ->> 'timeLeftSeconds'") }}
                                                                   as time_left_seconds,
        -- The lot's own close, which is later than the auction's: HiBid
        -- starts closing an auction at its bidCloseDateTime and then closes
        -- lots one after another, so an Aqara sensor in an auction "closing"
        -- at 19:00 was still open until 21:37. timeLeftTitle carries it as
        -- "Internet Bidding closes at: 9/26/2026 9:37:00 PM EST" (or "closed
        -- at" once done). The zone suffix is a label, not an offset: the
        -- time is local wall-clock in that region, "EST" included in
        -- September, verified against timeLeftSeconds on a live lot.
        -- Re-read every scrape, so a soft-close extension moves it too.
        (
            to_timestamp(
                substring(raw_json -> 'lotState' ->> 'timeLeftTitle'
                          from 'clos(?:es|ed) at: (\d{1,2}/\d{1,2}/\d{4} \d{1,2}:\d{2}:\d{2} [AP]M)'),
                'FMMM/FMDD/YYYY FMHH12:MI:SS AM'
            )::timestamp
            at time zone case substring(raw_json -> 'lotState' ->> 'timeLeftTitle'
                                        from ' ([A-Z]{3})\s*$')
                when 'AST' then 'America/Halifax'
                when 'CST' then 'America/Winnipeg'
                when 'MST' then 'America/Edmonton'
                when 'PST' then 'America/Vancouver'
                else 'America/Toronto'
            end
        )                                                          as lot_close_at,

        -- Free text in practice (" x 2"), so keep both readings.
        raw_json ->> 'bidQuantity'                      as bid_quantity_raw,
        {{ safe_int("raw_json ->> 'bidQuantity'") }}    as bid_quantity,
        {{ safe_int("raw_json ->> 'quantity'") }}       as quantity,
        raw_json ->> 'estimate'                         as estimate_text,

        (raw_json ->> 'shippingOffered')::boolean       as shipping_offered,
        {{ safe_int("raw_json ->> 'pictureCount'") }}   as picture_count,

        -- Present in the schema but never populated by the search endpoint;
        -- real distance is derived in silver_enhanced from postal centroids.
        nullif(raw_json ->> 'distanceMiles', '')::numeric as reported_distance_miles,

        (raw_json -> 'auction_data' ->> 'id')::bigint   as auction_id,

        raw_json                                        as raw_json

    from search_results

)

select * from renamed
