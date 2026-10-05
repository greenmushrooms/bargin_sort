"""
HiBid's GraphQL endpoint, called directly.

Since HiBid's PWA 1.24.1 (first seen 2026-09-30) the server-rendered pages no
longer carry search results in their Apollo state — the catalogue and the
/auctions list both render skeletons and fetch their data from the browser.
So the scrapers ask the same endpoint the browser does, with HiBid's own
queries (the *.graphql files beside this module, lifted from the PWA bundle).

The endpoint answers without a Cloudflare challenge, so a plain request
through the scraper's VPN proxy is enough; no FlareSolverr browser is needed.
A browser User-Agent is, though: a bare one gets an empty reply.
"""

import logging
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

HIBID_BASE_URL = "https://hibid.com"
GRAPHQL_URL = f"{HIBID_BASE_URL}/graphql"
TIMEOUT_SECONDS = 60
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/148.0 Safari/537.36"
)


def load_query(filename: str) -> str:
    return Path(__file__).with_name(filename).read_text()


def post(
    operation: str,
    query: str,
    variables: dict,
    proxy: str = "",
    referer: str = HIBID_BASE_URL,
) -> Optional[dict]:
    """
    Run one query and return its `data`, or None if the call failed.

    HiBid's client runs with errorPolicy "all", so partial data alongside
    errors is normal and is returned; only a response with no data is a loss.
    """
    try:
        response = requests.post(
            GRAPHQL_URL,
            json={"operationName": operation, "query": query, "variables": variables},
            headers={
                "User-Agent": USER_AGENT,
                "Origin": HIBID_BASE_URL,
                "Referer": referer,
            },
            proxies={"http": proxy, "https": proxy} if proxy else None,
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as e:
        logger.warning(f"{operation} request failed: {e}")
        return None

    data = payload.get("data")
    if not data:
        logger.warning(f"{operation} returned no data: {str(payload.get('errors'))[:300]}")
        return None
    return data
