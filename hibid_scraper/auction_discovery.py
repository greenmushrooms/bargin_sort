"""
HiBid auction discovery — the orchestrator's work queue.

One AuctionSearch call returns a page of auctions in the radius, each with
its close time, lot count and location. (It used to be read from the /auctions
page's SSR state; see hibid_graphql for why that stopped working.) That is everything needed to decide
what to scrape and when, without touching a single lot.

Results come back sorted by close time ascending, which is what makes the
horizon stop cheap: once a page opens past the horizon, every later page is
further out still. In practice page one alone reaches about six days ahead.

Yields the same (item_id, payload, category) triple as the lot scrapers, so
the existing scrape_source task drives this unchanged.
"""

import logging
import time
from datetime import datetime, timedelta
from typing import Iterator, Optional

import hibid_graphql
from config import Config
from fetcher import PageFetcher

logger = logging.getLogger(__name__)

HIBID_BASE_URL = "https://hibid.com"

# Auctions per page. HiBid caps the page at 100 regardless of what is asked,
# and reports that cap back as totalCount — so totalCount is a page length and
# not a universe size, and paging has to continue until a page comes back short.
AUCTIONS_PER_PAGE = 100

# Stop rather than page into next year. Only auctions closing within a day or
# two are ever acted on; the rest is headroom so a missed run can still catch
# up, and so the close-time history exists before an auction becomes urgent.
DEFAULT_HORIZON_DAYS = 14

# Guard against a pagination bug walking the whole site.
MAX_PAGES = 20

AUCTION_SEARCH_QUERY = hibid_graphql.load_query("auction_search.graphql")

# Attempts per page before discovery gives up, and the base backoff between
# them (multiplied by the attempt number).
PAGE_ATTEMPTS = 3
PAGE_BACKOFF_SECONDS = 8


class AuctionDiscoveryScraper(PageFetcher):
    """Lists auctions near a postal code, with their close times."""

    source = "hibid_auctions"

    @staticmethod
    def _close_datetime(auction: dict) -> Optional[datetime]:
        """
        The auction's close, as HiBid states it.

        Naive local time with no offset. Left naive here on purpose: the
        timezone it belongs to is a property of where the auction is, which is
        a question silver answers with a geocode, not one the scraper should
        guess at.
        """
        raw = auction.get("bidCloseDateTime")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            logger.warning(f"Unparseable bidCloseDateTime: {raw!r}")
            return None

    def _auction_search(self, page: int) -> Optional[list[dict]]:
        """One page of AuctionSearch results, [] past the end, None if lost."""
        for attempt in range(1, PAGE_ATTEMPTS + 1):
            data = hibid_graphql.post(
                "AuctionSearch",
                AUCTION_SEARCH_QUERY,
                {
                    "zip": self.config.zip_code,
                    "miles": int(self.config.radius_miles),
                    "pageNumber": page,
                    "pageLength": AUCTIONS_PER_PAGE,
                },
                proxy=self.config.flaresolverr_proxy,
                referer=f"{HIBID_BASE_URL}/auctions",
            )
            search = (data or {}).get("auctionSearch")
            if search:
                return (search.get("pagedResults") or {}).get("results") or []
            if attempt < PAGE_ATTEMPTS:
                time.sleep(PAGE_BACKOFF_SECONDS * attempt)
        return None

    def scrape_all(self) -> Iterator[tuple[str, dict, Optional[str]]]:
        """
        Page through auctions until the horizon or the end of the results.

        Yields: (auction_id, auction_payload, None)
        """
        horizon = datetime.now() + timedelta(days=self.config.discovery_horizon_days)
        test_limit = self.config.test_limit if self.config.test_mode else float("inf")

        logger.info(
            f"Discovering auctions: zip={self.config.zip_code}, "
            f"radius={self.config.radius_miles}mi, "
            f"horizon={self.config.discovery_horizon_days}d"
        )

        seen: set[str] = set()
        total = 0

        for page in range(1, MAX_PAGES + 1):
            results = self._auction_search(page)

            if results is None:
                # Not the end — the run is being cut short. Log it loudly so a
                # truncated discovery is not mistaken for a complete one.
                logger.error(
                    f"Giving up on auction page {page} after exhausting retries; "
                    f"discovery is incomplete beyond {total} auctions"
                )
                self.stats.errors += 1
                return

            if not results:
                logger.info(f"Reached the end of the auction list at page {page}")
                return

            self.stats.pages_scraped += 1
            page_closes: list[datetime] = []
            new_on_page = 0

            for result in results:
                auction = (result or {}).get("auction")
                if not isinstance(auction, dict):
                    continue
                # Stored payloads came from the Apollo cache and carried this.
                auction = {"__typename": "Auction", **auction}

                auction_id = auction.get("id")
                if auction_id is None:
                    logger.warning(f"Auction without id on page {page}, skipping")
                    self.stats.errors += 1
                    continue

                item_id = str(auction_id)
                if item_id in seen:
                    continue
                seen.add(item_id)
                new_on_page += 1

                closes_at = self._close_datetime(auction)
                if closes_at:
                    page_closes.append(closes_at)

                total += 1
                self.stats.items_found += 1
                yield (item_id, auction, None)

                if total >= test_limit:
                    logger.info(f"Test mode limit reached ({test_limit} auctions)")
                    return

            logger.info(
                f"Auction page {page}: {new_on_page} new "
                f"(closing {min(page_closes).date() if page_closes else '?'} to "
                f"{max(page_closes).date() if page_closes else '?'})"
            )

            if not new_on_page:
                logger.info(f"No new auctions on page {page}; stopping")
                return

            # Sorted ascending by close, so a page that opens past the horizon
            # means every remaining page is further out still.
            if page_closes and min(page_closes) > horizon:
                logger.info(
                    f"Page {page} opens past the {self.config.discovery_horizon_days}d "
                    f"horizon; stopping"
                )
                return

            if len(results) < AUCTIONS_PER_PAGE:
                logger.info("Short page received; end of the auction list")
                return

            self._delay()

        logger.warning(f"Hit the {MAX_PAGES}-page discovery cap")
