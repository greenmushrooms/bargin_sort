#!/usr/bin/env python3
"""
Wishlist alerts to Telegram — Prefect flow.

Answers "what turned up overnight that I said I wanted", once, per lot. The
matching rules are the `reference.wishlist` seed; this module only decides what
is *new*, formats it, and sends it.

Why a flow of its own rather than a tail on the scrape: the scrapes run at
05:30, 07:30 and 08:00 and each one only sees its own slice, so a notifier
bolted onto any of them would either fire three times a morning or miss
whatever the other two found. Run after all three and there is exactly one
message, assembled from the finished silver tables.

Deliberately once per lot, not once per run. A wishlist match stays matched for
the ~4 days its lot stays open, so re-announcing live matches daily would bury
the new ones. raw.wishlist_alerts records what has been said; the close time is
in the message so a single morning alert is enough to act on.

Configuration — the flow declines quietly if either is unset, so the deployment
is safe to create before the blocks exist:

    TELEGRAM_BOT_TOKEN   bargin-sort--telegram-bot-token
    TELEGRAM_CHAT_ID     bargin-sort--telegram-chat-id
"""

import base64
import html
import json
import logging
import sys
import time
from typing import Optional

import psycopg2

import requests
from prefect import flow, task
from psycopg2.extras import RealDictCursor

from config import Config
from database import Database
import hibid_graphql

# Telegram rejects anything over 4096 characters. Messages are assembled to sit
# under this instead, leaving room for the header that gets prepended to the
# first chunk and for multi-byte characters counted per code point.
MAX_MESSAGE_CHARS = 3500

TELEGRAM_TIMEOUT_SECONDS = 20

# Priority 1 rows are the ones worth interrupting someone for; the rest are
# still sent, just visually demoted.
PRIORITY_ICON = {1: "⭐", 2: "\U0001f539", 3: "▫️"}


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


logger = logging.getLogger(__name__)


# The live-lot and match logic is analyses/wishlist_check.sql, kept in step with
# it deliberately: that query is the thing a human runs to ask "is there one
# right now", and an alert that disagrees with it would be untrustworthy.
#
# The two additions here are the budget filter and the already-sent filter.
# Exclusions read the title plus the "Title:" line HiBid buries in the
# description rather than the whole description — the haystack matters, see the
# note in wishlist_check.sql.
#
# Raw string: the `[^\n]` in the buried-title pattern has to reach Postgres as
# a backslash and an n. Let Python collapse it to a newline and the class still
# happens to mean the same thing, which is exactly the kind of accident that
# survives review and breaks on the next edit.
WISHLIST_MATCH_SQL = r"""
WITH live AS (
  SELECT f.item_id, f.source, f.title, f.high_bid, f.min_bid, f.bid_count,
         f.lot_url, round(f.distance_km) AS km,
         coalesce(m.close_at, f.event_ends_at) AS close_at,
         coalesce(h.raw_json ->> 'description', '') AS descr,
         -- One photo per lot for the model to look at, and for the digest page.
         coalesce(h.raw_json -> 'featuredPicture' ->> 'hdThumbnailLocation',
                  (SELECT p.raw_json ->> 'image_url' FROM raw.police_auctions p
                    WHERE f.source = 'police' AND p.item_id = f.item_id
                    ORDER BY p.scraped_at DESC LIMIT 1)) AS image_url
  FROM silver_enhanced.fct_lots f
  LEFT JOIN silver_enhanced.auction_manifest m ON m.auction_id = f.auction_id
  LEFT JOIN LATERAL (SELECT hh.raw_json FROM raw.hibid hh
                      WHERE f.source = 'hibid' AND hh.item_id = f.item_id
                      ORDER BY hh.scraped_at DESC LIMIT 1) h ON true
  WHERE f.recency_rank = 1
    AND coalesce(m.close_at, f.event_ends_at) > now()
    AND f.lot_status = 'OPEN'
), named AS (
  SELECT l.*,
         l.title || ' ' ||
           coalesce(substring(l.descr from 'Title: ([^\n]*)'), '') AS full_title
  FROM live l
)
SELECT DISTINCT ON (w.slug, l.item_id)
       w.slug, w.label, w.priority, w.max_bid_cad, w.intent, w.notes,
       l.item_id, l.source, l.title, l.high_bid, l.min_bid, l.bid_count, l.km,
       l.lot_url, left(l.descr, 700) AS descr, l.image_url,
       to_char(l.close_at AT TIME ZONE 'America/Toronto', 'Dy HH24:MI') AS closes
FROM named l
JOIN reference.wishlist w
  ON  CASE w.match_scope WHEN 'title' THEN l.title
                         ELSE l.title || ' ' || l.descr END ~* w.match_regex
  AND l.full_title !~* w.exclude_regex
-- min_bid is what it would cost to enter, so it is the number to compare with
-- the cap. A lot already bid past the cap is not an opportunity, and alerting
-- on it would train the reader to skim.
WHERE coalesce(l.min_bid, l.high_bid, 0) <= w.max_bid_cad
  AND (%(include_seen)s OR NOT EXISTS (
        SELECT 1 FROM raw.wishlist_alerts a
        WHERE a.item_id = l.item_id AND a.slug = w.slug
      ))
ORDER BY w.slug, l.item_id, l.close_at
"""


@task(name="fetch_wishlist_matches")
def fetch_wishlist_matches(config: Config, include_seen: bool = False) -> list[dict]:
    """Live wishlist matches within budget that have not been announced yet
    (include_seen: already-announced ones too, for a dry-run preview)."""
    db = Database(config)
    try:
        db.connect()
        with db.conn.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(WISHLIST_MATCH_SQL, {"include_seen": include_seen})
            matches = [dict(row) for row in cursor.fetchall()]
    finally:
        db.close()

    # DISTINCT ON collapses per (slug, lot); this orders the survivors the way
    # the message reads — most wanted first, cheapest entry first within a row.
    matches.sort(key=lambda m: (m["priority"], m["label"], m["min_bid"] or 0))
    logger.info(f"{len(matches)} new wishlist matches within budget")
    return matches


# ---------------------------------------------------------------------------
# Vetting: the local model judges each match before it is announced.
#
# Keyword rules catch the product name but not the difference between a Sony
# WH-1000XM5 and a replacement ear pad for one, or a working robot vacuum and a
# box of its brushes. Those rows were most of the noise, so each match now goes
# to the llm-queue `wishlist_vet` topic (gemma, same model as the email and job
# topics) grouped by wishlist row, with the row's notes as the judging brief.
# ---------------------------------------------------------------------------

VET_TOPIC = "wishlist_vet"
# Behind email (8), ahead of jobs (5): lots close the same day.
VET_PRIORITY = 6
# Smaller than the text-only 15: each lot now carries a photo (~260 tokens to
# gemma), and num_ctx has to stay at job_eval's 12288 or ollama reloads.
VET_BATCH = 8
PHOTO_TIMEOUT_SECONDS = 15
VET_POLL_SECONDS = 10


def _photo(url: Optional[str]) -> Optional[str]:
    """The lot's photo as base64, or None. HiBid's CDN (Cloudflare) answers 403
    to a bare "Mozilla/5.0"; it serves the scraper's own user agent, the same
    one the GraphQL calls use. JPEG asked for, since it otherwise sends WebP."""
    if not url:
        return None
    try:
        r = requests.get(url, timeout=PHOTO_TIMEOUT_SECONDS, headers={
            "User-Agent": hibid_graphql.USER_AGENT, "Referer": "https://hibid.com/",
            "Accept": "image/jpeg,image/png;q=0.9,*/*;q=0.5"})
    except requests.RequestException:
        return None
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/"):
        return None
    return base64.b64encode(r.content).decode()


def _vet_payload(rows: list[dict]) -> dict:
    """Prompt inputs plus the photos, in lot order. Each lot says which photo is
    its own, since a lot without one would otherwise shift every later pairing."""
    head = rows[0]
    cap = head["max_bid_cad"]
    lots, images = [], []
    for i, m in enumerate(rows):
        desc = " ".join(str(m.get("descr") or "").split())[:500]
        img = _photo(m.get("image_url"))
        if img:
            images.append(img)
        photo = f"photo #{len(images)}" if img else "no photo"
        lots.append(
            f"[{i}] {m['title']}  ({photo})\n"
            f"    entry bid {_money(m['min_bid'])}, current {_money(m['high_bid'])}, "
            f"{m['bid_count'] if m['bid_count'] is not None else '?'} bids, {m['km']} km\n"
            f"    description: {desc or '(none)'}"
        )
    inputs = {
        "wishlist": head["label"],
        "intent": "to resell" if head.get("intent") == "resale" else "for his own use",
        "cap": "no budget cap" if cap is None or float(cap) >= 99999 else f"max ${float(cap):,.0f} CAD",
        "notes": head.get("notes") or "(none)",
        "lots": "\n".join(lots),
    }
    return {"inputs": inputs, **({"images": images} if images else {})}


def _queue_conn(config: Config):
    conn = psycopg2.connect(host=config.db_host, port=config.db_port, user=config.db_user,
                            password=config.db_password, dbname=config.queue_db_name)
    conn.autocommit = True
    return conn


@task(name="vet_wishlist_matches")
def vet_matches(config: Config, matches: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Split matches into (send, skip) using the local model. Every match comes
    back in one list or the other; a match the model did not answer in time is
    sent, marked unvetted, rather than dropped.
    """
    if not matches:
        return [], []
    groups: dict[str, list[dict]] = {}
    for m in matches:
        groups.setdefault(m["slug"], []).append(m)
    batches = [rows[i:i + VET_BATCH] for rows in groups.values() for i in range(0, len(rows), VET_BATCH)]

    conn = _queue_conn(config)
    try:
        pending: dict[int, list[dict]] = {}
        with conn.cursor() as cur:
            for rows in batches:
                cur.execute(
                    "INSERT INTO llm_queue.tasks (topic, payload, priority) VALUES (%s, %s, %s) RETURNING id",
                    (VET_TOPIC, json.dumps(_vet_payload(rows)), VET_PRIORITY),
                )
                pending[cur.fetchone()[0]] = rows
        logger.info(f"Vetting {len(matches)} matches in {len(pending)} queue tasks")

        deadline = time.time() + config.wishlist_vet_timeout_s
        results: dict[int, tuple[str, object]] = {}
        while len(results) < len(pending) and time.time() < deadline:
            with conn.cursor() as cur:
                cur.execute("SELECT id, status, result FROM llm_queue.tasks "
                            "WHERE id = ANY(%s) AND status IN ('done', 'failed')",
                            (list(set(pending) - set(results)),))
                for tid, status, result in cur.fetchall():
                    results[tid] = (status, result)
            if len(results) < len(pending):
                time.sleep(VET_POLL_SECONDS)
    finally:
        conn.close()

    send, skip = [], []
    for tid, rows in pending.items():
        status, result = results.get(tid, ("timeout", None))
        verdicts = {}
        if status == "done":
            try:
                data = result if isinstance(result, dict) else json.loads(result)
                verdicts = {int(v["i"]): v for v in data.get("lots", [])}
            except (TypeError, ValueError, KeyError) as e:
                logger.warning(f"vet task {tid}: unusable result ({e})")
        else:
            logger.warning(f"vet task {tid}: {status}; sending its {len(rows)} lots unvetted")
        for i, m in enumerate(rows):
            v = verdicts.get(i)
            if v is None:
                send.append({**m, "vet": None})
            elif v.get("keep"):
                send.append({**m, "vet": v})
            else:
                skip.append({**m, "vet": v})
    logger.info(f"Vetting kept {len(send)}, skipped {len(skip)}")
    return send, skip


def rank_and_cap(config: Config, send: list[dict], skip: list[dict]) -> tuple[list[dict], list[dict]]:
    """Keep lots scoring >= wishlist_min_score, best first. No count cap: the
    score is the filter, and the digest page shows every pick (the Telegram
    message only previews the top few). Unvetted lots (model did not answer)
    ride along after the vetted ones, since nothing is known against them."""
    vetted = sorted((m for m in send if m.get("vet")), key=lambda m: -int(m["vet"].get("score") or 0))
    unvetted = [m for m in send if not m.get("vet")]
    top, rest = [], []
    for m in vetted:
        (top if int(m["vet"].get("score") or 0) >= config.wishlist_min_score else rest).append(m)
    logger.info(f"Ranking: {len(top)} picks (score >= {config.wishlist_min_score}), "
                f"holding back {len(rest)}, unvetted {len(unvetted)}")
    return top + unvetted, skip + rest


def _alert_row(m: dict, verdict: str) -> tuple:
    vet = m.get("vet") or {}
    return (m["item_id"], m["slug"], m["high_bid"], verdict, vet.get("why"), vet.get("est_value_cad"),
            vet.get("score"), m.get("image_url"))


ALERT_INSERT = """
    INSERT INTO raw.wishlist_alerts (item_id, slug, high_bid, verdict, reason, est_value_cad, score, image_url)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (item_id, slug) DO NOTHING
"""


def record_skipped(config: Config, skipped: list[dict]) -> None:
    """Remember skipped lots so tomorrow's run does not ask about them again."""
    if not skipped:
        return
    db = Database(config)
    try:
        db.connect()
        with db.conn.cursor() as cursor:
            cursor.executemany(ALERT_INSERT, [_alert_row(m, "skipped") for m in skipped])
        db.conn.commit()
    finally:
        db.close()


def _money(value) -> str:
    """Format a bid the way the site does, dropping a pointless .00."""
    if value is None:
        return "-"
    number = float(value)
    return f"${number:,.0f}" if number == int(number) else f"${number:,.2f}"


def _lot_block(match: dict) -> str:
    """One lot, as two lines: a linked title and its numbers."""
    title = html.escape(str(match["title"] or "").strip())
    url = html.escape(str(match["lot_url"] or ""), quote=True)

    facts = [f"{_money(match['high_bid'])} now"]
    if match["min_bid"] is not None:
        facts.append(f"{_money(match['min_bid'])} to enter")
    # Omitted rather than shown as zero when unknown: Police Auctions does not
    # publish a bid count, and "0 bids" there would read as "nobody wants it".
    if match["bid_count"] is not None:
        facts.append(f"{match['bid_count']} bids")
    if match["km"] is not None:
        facts.append(f"{int(match['km'])} km")
    if match["closes"]:
        facts.append(f"closes {match['closes']}")

    line = f'• <a href="{url}">{title}</a>\n  <i>{" · ".join(facts)}</i>'
    vet = match.get("vet")
    if vet:
        est = vet.get("est_value_cad")
        worth = f"worth ~{_money(est)} · " if est else ""
        line += f"\n  🤖 {html.escape(worth + str(vet.get('why') or ''))}"
    elif "vet" in match:
        line += "\n  🤖 <i>not vetted (queue busy)</i>"
    return line


def format_alert_messages(matches: list[dict]) -> list[tuple[str, list[dict]]]:
    """
    Render matches as (message_text, lots_in_that_message) pairs.

    Paired rather than returned as bare strings so the caller can record
    exactly the lots a successful send covered. Splitting one big alert into
    chunks means a partial failure is possible, and the lots in an unsent chunk
    have to stay unrecorded so tomorrow's run retries them.
    """
    if not matches:
        return []

    messages: list[tuple[str, list[dict]]] = []
    blocks: list[str] = []
    covered: list[dict] = []
    current_label: Optional[str] = None
    length = 0

    def flush() -> None:
        nonlocal blocks, covered, length, current_label
        if blocks:
            messages.append(("\n".join(blocks), covered))
        blocks, covered, length = [], [], 0
        current_label = None

    for match in matches:
        parts = []
        if match["label"] != current_label:
            icon = PRIORITY_ICON.get(match["priority"], "")
            cap = _money(match["max_bid_cad"])
            heading = html.escape(str(match["label"]))
            parts.append(f"\n{icon} <b>{heading}</b>  <i>(cap {cap})</i>")

        parts.append(_lot_block(match))
        addition = "\n".join(parts)

        # Start a new message rather than overrun; repeat the heading there so a
        # chunk boundary never orphans a lot under no heading at all.
        if length and length + len(addition) > MAX_MESSAGE_CHARS:
            # "cont." only when the break genuinely splits one wishlist row. A
            # boundary that happens to fall where a new row starts is not a
            # continuation of anything, and saying so would misdescribe it.
            continued = match["label"] == current_label
            flush()
            icon = PRIORITY_ICON.get(match["priority"], "")
            cap = _money(match["max_bid_cad"])
            heading = html.escape(str(match["label"]))
            note = "cont. cap" if continued else "cap"
            addition = (
                f"\n{icon} <b>{heading}</b>  <i>({note} {cap})</i>\n"
                + _lot_block(match)
            )

        blocks.append(addition)
        covered.append(match)
        length += len(addition)
        current_label = match["label"]

    flush()

    lot_count = len(matches)
    total = len(messages)
    header = (
        f"\U0001f3f7️ <b>Wishlist matches</b> — {lot_count} new "
        f"lot{'s' if lot_count != 1 else ''}"
    )

    # Number every part, not just the first. A reader who gets 3 of 4 because
    # the last send failed can see that they did, which is the whole point of
    # counting them.
    for index, (text, lots) in enumerate(messages):
        prefix = header if index == 0 else "\U0001f3f7️ <b>Wishlist matches</b>"
        if total > 1:
            prefix += f"  <i>({index + 1}/{total})</i>"
        messages[index] = (f"{prefix}\n{text}", lots)
    return messages


def format_digest_message(config: Config, matches: list[dict]) -> list[tuple[str, list[dict]]]:
    """Vetted runs: ONE message — a count, the top few picks, and a link to the
    digest page that lists them all with photos and live bids. One message a
    morning instead of a lot-by-lot feed is the point."""
    if not matches:
        return []
    url = html.escape(config.wishlist_page_url, quote=True)
    # The bare URL, not an <a> label: Telegram drops links to hosts without a
    # TLD, and an IP shown as text is linkified on the phone (home VPN).
    lines = [f'\U0001f3f7\ufe0f <b>{len(matches)} pick{"s" if len(matches) != 1 else ""} today</b>\n{url}']
    for m in matches[:config.wishlist_digest_lines]:
        vet = m.get("vet") or {}
        title = html.escape(str(m["title"] or "").strip())[:60]
        lot = html.escape(str(m["lot_url"] or ""), quote=True)
        score = f"<b>{vet['score']}</b> " if vet.get("score") else "· "
        entry = m["min_bid"] if m["min_bid"] is not None else m["high_bid"]
        est = f" → ~{_money(vet['est_value_cad'])}" if vet.get("est_value_cad") else ""
        when = f" · {m['closes']}" if m.get("closes") else ""
        lines.append(f'{score}<a href="{lot}">{title}</a> {_money(entry)}{est}{when}')
    more = len(matches) - config.wishlist_digest_lines
    if more > 0:
        lines.append(f"<i>+{more} more on the list</i>")
    return [("\n".join(lines), matches)]


def send_telegram_message(text: str, bot_token: str, chat_id: str) -> bool:
    """Send one message. Returns whether Telegram accepted it."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        response = requests.post(
            url,
            data={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                # Auction pages render as a large unhelpful card otherwise, and
                # a batch of ten lots would be mostly preview.
                "disable_web_page_preview": True,
            },
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
        payload = response.json()
    except (requests.RequestException, ValueError) as e:
        logger.error(f"Telegram send failed: {e}")
        return False

    if not payload.get("ok"):
        logger.error(
            f"Telegram rejected message: {payload.get('description')} "
            f"— preview: {text[:120]}"
        )
        return False
    return True


@task(name="send_wishlist_alerts")
def send_wishlist_alerts(config: Config, matches: list[dict], dry_run: bool) -> dict:
    """
    Send the alerts and record what actually went out.

    Recording follows the send, per chunk, so a Bot API failure costs a repeat
    tomorrow rather than silence forever.
    """
    vetted_run = any("vet" in m for m in matches)
    messages = format_digest_message(config, matches) if vetted_run else format_alert_messages(matches)
    if not messages:
        logger.info("No new wishlist matches — nothing to send")
        return {"matches": 0, "messages": 0, "sent": 0, "recorded": 0, "dry_run": dry_run}

    if dry_run:
        for text, lots in messages:
            logger.info(f"Dry run — would send {len(lots)} lots:\n{text}")
        return {
            "matches": len(matches),
            "messages": len(messages),
            "sent": 0,
            "recorded": 0,
            "dry_run": True,
        }

    sent = 0
    recorded = 0
    db = Database(config)
    try:
        db.connect()
        for text, lots in messages:
            if not send_telegram_message(
                text, config.telegram_bot_token, config.telegram_chat_id
            ):
                # Leave this chunk and every later one unrecorded so the next
                # run picks them up. Carrying on would keep hammering an API
                # that has already said no.
                logger.error(
                    f"Stopping after {sent} of {len(messages)} messages; "
                    f"{len(lots)} lots left unrecorded for the next run"
                )
                break
            sent += 1

            with db.conn.cursor() as cursor:
                cursor.executemany(ALERT_INSERT, [
                    _alert_row(lot, "sent" if lot.get("vet") else "sent_unvetted" if "vet" in lot else "sent")
                    for lot in lots])
            db.conn.commit()
            recorded += len(lots)
    finally:
        db.close()

    result = {
        "matches": len(matches),
        "messages": len(messages),
        "sent": sent,
        "recorded": recorded,
        "dry_run": False,
    }
    logger.info(f"Wishlist alerts: {result}")

    # A partial send is a real failure — silver is fine but the reader did not
    # get told, and a green run would hide that.
    if sent < len(messages):
        raise RuntimeError(
            f"Only {sent} of {len(messages)} wishlist alert messages were sent"
        )
    return result


@flow(name="notify_wishlist")
def notify_wishlist(dry_run: bool = False, preview_file: Optional[str] = None) -> dict:
    """
    Send new wishlist matches to Telegram.

    `dry_run` formats and logs the messages without sending or recording them,
    which is how a new wishlist row should be checked before it is trusted with
    a schedule. `preview_file` (dry runs only) re-judges already-announced live
    lots too and writes the picks and held-back lots there as JSON, which the
    digest page renders with ?preview=1.
    """
    setup_logging()

    config = Config.from_env()

    # Not an error: the notifier is optional infrastructure and the rest of the
    # project runs without it. Failing here would turn "the blocks are not
    # created yet" into a red deployment every morning.
    if not config.telegram_bot_token or not config.telegram_chat_id:
        logger.warning(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID unset — skipping wishlist alerts"
        )
        return {"skipped": "telegram not configured"}

    preview = bool(dry_run and preview_file)
    matches = fetch_wishlist_matches(config, include_seen=preview)
    skipped: list[dict] = []
    if config.wishlist_vet and matches:
        matches, skipped = vet_matches(config, matches)
        matches, skipped = rank_and_cap(config, matches, skipped)
        for m in skipped:
            logger.info(f"Skipped [{m['slug']}] {m['title']} — {(m['vet'] or {}).get('why')}")
        if not dry_run:
            record_skipped(config, skipped)
    if preview:
        def row(m, verdict):
            return {**{k: m.get(k) for k in ("item_id", "slug", "label", "source", "title", "lot_url", "high_bid",
                                              "min_bid", "image_url")},
                    "verdict": verdict, "score": (m.get("vet") or {}).get("score"),
                    "reason": (m.get("vet") or {}).get("why"),
                    "est_value_cad": (m.get("vet") or {}).get("est_value_cad")}
        with open(preview_file, "w") as f:
            json.dump([row(m, "sent") for m in matches] + [row(m, "skipped") for m in skipped], f, default=str)
        logger.info(f"Preview written to {preview_file}")
    result = send_wishlist_alerts(config, matches, dry_run=dry_run)
    return {**result, "skipped_by_vet": len(skipped)}


if __name__ == "__main__":
    pf = sys.argv[sys.argv.index("--preview") + 1] if "--preview" in sys.argv else None
    notify_wishlist(dry_run="--dry-run" in sys.argv or pf is not None, preview_file=pf)
