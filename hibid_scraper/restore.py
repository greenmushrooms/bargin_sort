#!/usr/bin/env python3
"""
Habitat ReStore GTA watcher — Prefect flow.

habitatrestore.ca is a Shopify store with ~112k items across every GTA ReStore.
Crawling it is not on offer: products.json and the per-collection feeds answer
429 `local_rate_limited` even to a single slow request. The shop's own search
(/search/suggest.json) does answer, but returns at most 10 results a query.

So this watches by search rather than by crawl. It asks a fixed list of
questions — the Crate & Barrel family, and night tables, bookshelves and wooden dressers per Toronto store — and
keeps whatever answers. Specific queries are what keep the 10-result cap from
mattering: "nightstand etobicoke" ranks Etobicoke nightstands first, where a
bare "nightstand" ranks the whole chain's.

The trade-off is plain: an item that none of the queries would surface is never
seen. That is the point of the design — it is cheap and polite, and it feeds the
Telegram alerts — not a limitation to engineer around.

Alerts go out once per item (raw.restore_items.notified_at, set only after the
Bot API confirms). Only Toronto stores alert; other stores' items are stored.

Same Telegram configuration as notify.py.
"""

import html
import logging
import re
import sys
import time
from typing import Optional

import requests
from prefect import flow
from psycopg2.extras import RealDictCursor, execute_values

from config import Config
from database import Database
from notify import send_telegram_message

BASE = "https://habitatrestore.ca"
SUGGEST_URL = f"{BASE}/search/suggest.json"

# Shopify vendor values that are Toronto stores. Everything else (Oshawa,
# Newmarket, ...) is stored but does not alert.
TORONTO_STORES = ("Etobicoke", "East York", "North York", "Scarborough")

# The Crate & Barrel family. Sub-brands matter: CB2 and Crate & Kids are sold
# as their own brands but are the same company.
BRAND_QUERIES = (
    "crate and barrel",
    "crate & barrel",
    "cb2",
    "crate & kids",
    "crate and kids",
)
BRAND_RE = re.compile(
    r"crate\s*(&|and|&amp;)\s*(barrel|kids)|\bcb2\b", re.IGNORECASE
)

NIGHT_TABLE_TERMS = ("nightstand", "night stand", "bedside table")
NIGHT_TABLE_RE = re.compile(
    r"night\s?stands?|night\s?tables?|bedside (table|cabinet|chest)|nighstand",
    re.IGNORECASE,
)
# Unlike the auction wishlist row this does not require "wood" in the title.
# ReStore stock is sparse one-offs, so a few extra nightstands cost nothing,
# and titles like '30"W Night Stand with Two Drawers' never name the material.
# Non-wood materials are still excluded. The misspelling "Nighstand" is real —
# it is in the live Regal French Provincial set — hence the extra alternative.
NIGHT_TABLE_EXCLUDE_RE = re.compile(
    r"faux|engineered|\bmdf\b|particle|metal|glass|plastic|acrylic|mirror"
    r"|wicker|rattan|\blamps?\b|\bcover\b",
    re.IGNORECASE,
)

BOOKSHELF_TERMS = ("bookshelf", "bookcase")
BOOKSHELF_RE = re.compile(r"book ?(shelf|shelves|case)s?|\betagere\b", re.IGNORECASE)
BOOKSHELF_EXCLUDE_RE = re.compile(
    r"\bkids?\b|\btoys?\b|\bmini\b|\bcube\b|bookends?|\blamps?\b|\blights?\b"
    r"|\bcover\b|\bladder\b|folding",
    re.IGNORECASE,
)

DRESSER_TERMS = ("dresser", "chest of drawers")
DRESSER_RE = re.compile(r"dressers?|chests? of drawers|tallboy|highboy|lowboy", re.IGNORECASE)
# For a kids' room, so wood has to be named in the title: ReStore also sells
# plenty of laminate and particleboard dressers. Excludes are non-wood or
# non-furniture hits ("dresser" also matches dresser-top organisers).
DRESSER_WOOD_RE = re.compile(
    r"wood|walnut|\boak\b|\bpine\b|teak|mahogany|\bmaple\b|cherry|acacia"
    r"|birch|cedar|rustic|antique|vintage|solid|provincial",
    re.IGNORECASE,
)
DRESSER_EXCLUDE_RE = re.compile(
    r"faux|engineered|\bmdf\b|particle|metal|glass|plastic|mirror|\bmirrors?\b"
    r"|organi[sz]er|\btop\b|\bset of 6\b|vanity",
    re.IGNORECASE,
)

# Seconds between requests. A single request to products.json was refused,
# so this is deliberately slower than anything that has been seen to work.
REQUEST_DELAY_SECONDS = 7
REQUEST_TIMEOUT_SECONDS = 20
USER_AGENT = "Mozilla/5.0 (compatible; bargin-sort restore-watch)"

logger = logging.getLogger(__name__)


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def build_queries() -> list[str]:
    queries = list(BRAND_QUERIES)
    for term in NIGHT_TABLE_TERMS:
        for store in TORONTO_STORES:
            queries.append(f"{term} {store}")
    for term in DRESSER_TERMS:
        for store in TORONTO_STORES:
            queries.append(f"{term} {store}")
    for term in BOOKSHELF_TERMS:
        for store in TORONTO_STORES:
            queries.append(f"{term} {store}")
    return queries


def classify(title: str, store: Optional[str]) -> Optional[str]:
    """'brand', 'night_table', or None. Brand wins over night table."""
    if BRAND_RE.search(title):
        return "brand"
    if NIGHT_TABLE_RE.search(title) and not NIGHT_TABLE_EXCLUDE_RE.search(title):
        return "night_table"
    if (DRESSER_RE.search(title) and DRESSER_WOOD_RE.search(title)
            and not DRESSER_EXCLUDE_RE.search(title)):
        return "dresser"
    if BOOKSHELF_RE.search(title) and not BOOKSHELF_EXCLUDE_RE.search(title):
        return "bookshelf"
    return None


def search(session: requests.Session, query: str) -> Optional[list[dict]]:
    """One suggest query. None means it could not be answered (not 'no hits')."""
    params = {
        "q": query,
        "resources[type]": "product",
        "resources[limit]": 10,
        "resources[options][fields]": "title,vendor,tag,product_type",
    }
    for attempt in range(3):
        try:
            resp = session.get(SUGGEST_URL, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            logger.warning(f"{query!r}: {exc}")
            time.sleep(REQUEST_DELAY_SECONDS * (attempt + 1))
            continue
        if resp.status_code == 429:
            # Back off hard; the shop has said it is unhappy.
            wait = 30 * (attempt + 1)
            logger.warning(f"{query!r}: 429, waiting {wait}s")
            time.sleep(wait)
            continue
        if resp.status_code != 200:
            logger.warning(f"{query!r}: HTTP {resp.status_code}")
            return None
        try:
            return resp.json()["resources"]["results"]["products"]
        except (ValueError, KeyError):
            logger.warning(f"{query!r}: unexpected response shape")
            return None
    return None


def _image(product: dict) -> Optional[str]:
    img = product.get("image") or (product.get("featured_image") or {}).get("url")
    if img and img.startswith("//"):
        img = "https:" + img
    return img


def to_row(product: dict) -> tuple:
    url = product["url"].split("?")[0]
    handle = url.rsplit("/", 1)[-1]
    store = product.get("vendor")
    try:
        price = float(product.get("price"))
    except (TypeError, ValueError):
        price = None
    return (
        handle,
        product["title"],
        store,
        price,
        product.get("type") or None,
        list(product.get("tags") or []),
        _image(product),
        f"{BASE}{url}",
        classify(product["title"], store),
    )


def run_searches(queries: list[str]) -> tuple[dict[str, tuple], int]:
    """Returns (rows by handle, queries that could not be answered)."""
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    rows: dict[str, tuple] = {}
    failed = 0
    for i, query in enumerate(queries):
        if i:
            time.sleep(REQUEST_DELAY_SECONDS)
        products = search(session, query)
        if products is None:
            failed += 1
            continue
        for product in products:
            row = to_row(product)
            rows[row[0]] = row
        logger.info(f"{query!r}: {len(products)} results")
    return rows, failed


UPSERT_SQL = """
INSERT INTO raw.restore_items
    (handle, title, store, price_cad, product_type, tags, image_url, url, watch)
VALUES %s
ON CONFLICT (handle) DO UPDATE SET
    title = EXCLUDED.title,
    store = EXCLUDED.store,
    price_cad = EXCLUDED.price_cad,
    product_type = EXCLUDED.product_type,
    tags = EXCLUDED.tags,
    image_url = EXCLUDED.image_url,
    url = EXCLUDED.url,
    watch = EXCLUDED.watch,
    last_seen_at = CURRENT_TIMESTAMP
"""


def store_rows(db: Database, rows: dict[str, tuple]) -> None:
    if not rows:
        return
    with db.conn.cursor() as cur:
        execute_values(cur, UPSERT_SQL, list(rows.values()))
    db.conn.commit()


def fetch_unnotified(db: Database) -> list[dict]:
    with db.conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT handle, title, store, price_cad, url, image_url, watch
              FROM raw.restore_items
             WHERE watch IS NOT NULL
               AND notified_at IS NULL
               AND store = ANY(%s)
             ORDER BY watch, first_seen_at
            """,
            (list(TORONTO_STORES),),
        )
        return cur.fetchall()


def mark_notified(db: Database, handles: list[str]) -> None:
    with db.conn.cursor() as cur:
        cur.execute(
            "UPDATE raw.restore_items SET notified_at = CURRENT_TIMESTAMP "
            "WHERE handle = ANY(%s)",
            (handles,),
        )
    db.conn.commit()


def format_item(item: dict) -> str:
    kind = {"brand": "Crate & Barrel family", "night_table": "Night table",
            "bookshelf": "Bookshelf", "dresser": "Wooden dresser (kids room)"}[item["watch"]]
    price = f"${float(item['price_cad']):.0f}" if item["price_cad"] is not None else "?"
    title = html.escape(item["title"])
    return (
        f"<b>ReStore GTA - {html.escape(item['store'])}</b> ({kind})\n"
        f'<a href="{item["url"]}">{title}</a> - {price}'
    )


def send_item(item: dict, token: str, chat_id: str) -> bool:
    """Photo if there is one and Telegram accepts it, otherwise plain message."""
    if item["image_url"]:
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={
                    "chat_id": chat_id,
                    "photo": item["image_url"],
                    "caption": format_item(item),
                    "parse_mode": "HTML",
                },
                timeout=30,
            )
            if resp.ok:
                return True
        except requests.RequestException:
            pass
    return send_telegram_message(format_item(item), token, chat_id)


@flow(name="restore_watch")
def restore_watch(dry_run: bool = False, baseline: bool = False) -> dict:
    """
    Search the ReStore shop, store what is found, alert on new Toronto hits.

    `dry_run` searches and stores but sends and records nothing. `baseline`
    marks everything currently found as already announced without sending —
    how to start the watch on a shop whose current stock you have already seen.
    """
    setup_logging()
    config = Config.from_env()

    rows, failed = run_searches(build_queries())
    logger.info(f"{len(rows)} distinct items from {len(build_queries())} queries "
                f"({failed} unanswered)")

    db = Database(config)
    sent = 0
    try:
        db.connect()
        store_rows(db, rows)
        pending = fetch_unnotified(db)
        result = {"items": len(rows), "failed_queries": failed,
                  "pending": len(pending), "sent": 0, "dry_run": dry_run,
                  "baseline": baseline}

        if baseline and not dry_run:
            mark_notified(db, [p["handle"] for p in pending])
            result["baselined"] = len(pending)
            return result

        for item in pending:
            if dry_run:
                logger.info(f"Dry run - would send:\n{format_item(item)}")
                continue
            if not config.telegram_bot_token or not config.telegram_chat_id:
                logger.warning("Telegram not configured - skipping alerts")
                break
            if not send_item(item, config.telegram_bot_token, config.telegram_chat_id):
                logger.error(f"Stopping after {sent} sends; the rest stay unrecorded")
                break
            mark_notified(db, [item["handle"]])
            sent += 1
        result["sent"] = sent
    finally:
        db.close()

    if failed == len(build_queries()):
        raise RuntimeError("Every ReStore search failed - shop blocking or down")
    if not dry_run and sent < len(pending) and config.telegram_bot_token:
        raise RuntimeError(f"Only {sent} of {len(pending)} ReStore alerts sent")
    logger.info(f"ReStore watch: {result}")
    return result


if __name__ == "__main__":
    restore_watch(dry_run="--dry-run" in sys.argv, baseline="--baseline" in sys.argv)
