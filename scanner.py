"""Weather contract discovery and parsing for WeatherArb.

Scans simmer-sdk markets for weather/temperature contracts, parses question
text into structured WeatherContract objects, and optionally imports external
Kalshi markets before scanning.
"""

from __future__ import annotations

import functools
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import httpx

from simmer_sdk import SimmerClient

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# City alias mapping — normalises abbreviations and common variants to the
# canonical keys used in config.CITY_COORDS / config.CITY_TIERS.
# ---------------------------------------------------------------------------
CITY_ALIASES: dict[str, str] = {
    # NYC
    "new york city":  "NYC",
    "new york":       "NYC",
    "nyc":            "NYC",
    "manhattan":      "NYC",
    # Miami
    "miami":          "Miami",
    # LA
    "los angeles":    "LA",
    "la":             "LA",
    # Chicago
    "chicago":        "Chicago",
    # Denver
    "denver":         "Denver",
    # Atlanta
    "atlanta":        "Atlanta",
    # Dallas
    "dallas":         "Dallas",
    # Phoenix
    "phoenix":        "Phoenix",
    # Seattle
    "seattle":        "Seattle",
    # Houston
    "houston":        "Houston",
    # San Francisco
    "san francisco":  "San Francisco",
    "sf":             "San Francisco",
    # Boston
    "boston":          "Boston",
    # New Orleans (Kalshi KXHIGHTNOLA)
    "new orleans":    "New Orleans",
    "nola":           "New Orleans",
    # Additional major Kalshi cities
    "washington":     "Washington",
    "washington dc":  "Washington",
    "washington d.c.":"Washington",
    "dc":             "Washington",
    "detroit":        "Detroit",
    "minneapolis":    "Minneapolis",
    "philadelphia":   "Philadelphia",
    "philly":         "Philadelphia",
    "las vegas":      "Las Vegas",
    "austin":         "Austin",
    "sacramento":     "Sacramento",
    "st. louis":      "St. Louis",
    "st louis":       "St. Louis",
    "salt lake city": "Salt Lake City",
    # International cities
    "auckland":       "Auckland",
    "beijing":        "Beijing",
    "busan":          "Busan",
    "chengdu":        "Chengdu",
    "chongqing":      "Chongqing",
    "guangzhou":      "Guangzhou",
    "hong kong":      "Hong Kong",
    "jakarta":        "Jakarta",
    "karachi":        "Karachi",
    "kuala lumpur":   "Kuala Lumpur",
    "kuala lampur":   "Kuala Lumpur",   # common misspelling on Polymarket
    "london":         "London",
    "lucknow":        "Lucknow",
    "manila":         "Manila",
    "paris":          "Paris",
    "san fransisco":  "San Francisco",  # common misspelling on Polymarket
    "seoul":          "Seoul",
    "shanghai":       "Shanghai",
    "shenzhen":       "Shenzhen",
    "singapore":      "Singapore",
    "taipei":         "Taipei",
    "tokyo":          "Tokyo",
    "toronto":        "Toronto",
    "wuhan":          "Wuhan",
}

# Search queries used to find weather contracts across both simmer markets and
# importable external markets.
SEARCH_QUERIES: list[str] = [
    "temperature",
    "high temp",
    "weather",
    "°F",
    # Major city names that Kalshi offers weather markets for
    "New York",
    "Miami",
    "Chicago",
    "Los Angeles",
    "Houston",
    "Dallas",
    "Phoenix",
    "Denver",
    "Atlanta",
    "Seattle",
    "Boston",
    "San Francisco",
    "New Orleans",
]

# ---------------------------------------------------------------------------
# Month lookup for text date parsing
# ---------------------------------------------------------------------------
MONTH_MAP: dict[str, int] = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
CLOB_SAMPLING_URL = "https://clob.polymarket.com/sampling-markets"


def _c_to_f(celsius: float) -> float:
    """Convert Celsius to Fahrenheit."""
    return celsius * 9.0 / 5.0 + 32.0


@dataclass
class WeatherContract:
    """A parsed weather/temperature prediction-market contract."""

    market_id: str
    question: str
    city: str                # Canonical city name (matches config keys)
    threshold_f: float       # Temperature threshold in °F (lower bound for range/exact)
    date: str                # Resolution date as YYYY-MM-DD
    yes_price: float         # Current YES price (0-1)
    no_price: float          # Current NO price (1 - yes_price)
    volume: float            # Approximate volume (USD)
    resolves_at: str         # ISO timestamp string for resolution
    market_type: str = "exceedance"  # "exceedance" | "range" | "exact"
    threshold_hi_f: float = 0.0      # Upper bound in °F for range/exact markets
    yes_token_id: str = ""   # Polymarket CLOB token ID for YES outcome
    no_token_id: str = ""    # Polymarket CLOB token ID for NO outcome
    polymarket_url: str = "" # Source URL for the market


# ---------------------------------------------------------------------------
# Regex patterns — tried in order; first match wins.
# ---------------------------------------------------------------------------
# Kalshi canonical: "Will the high temperature in New York City be 80°F or above on April 17?"
_PATTERN_KALSHI_CANONICAL = re.compile(
    r"(?:will\s+)?the\s+(?:high\s+)?temp(?:erature)?\s+in\s+"
    r"(?P<city>[A-Za-z\s.]+?)\s+"
    r"(?:be\s+)?(?:at\s+or\s+)?(?:above|or\s+above|at\s+least|over|exceed)?\s*"
    r"(?P<temp>\d+(?:\.\d+)?)\s*(?:°|degrees?\s*)F"
    r".*?(?:on\s+)?(?P<date_text>[A-Za-z]+\s+\d{1,2}(?:,?\s*\d{4})?)",
    re.IGNORECASE,
)

# Shorter variant: "NYC high temperature above 75°F on 2026-04-18?"
_PATTERN_SHORT = re.compile(
    r"(?P<city>[A-Za-z\s.]+?)\s+"
    r"(?:high\s+)?temp(?:erature)?\s+"
    r"(?:(?:at\s+or\s+)?above|over|at\s+least|exceed(?:ing)?|>=?)\s*"
    r"(?P<temp>\d+(?:\.\d+)?)\s*(?:°|degrees?\s*)F"
    r".*?(?:on\s+)?(?P<date_iso>\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)

# "Will it be above 80°F in NYC on April 17?"
_PATTERN_INVERTED = re.compile(
    r"(?:will\s+it\s+be\s+)?(?:(?:at\s+or\s+)?above|over|at\s+least)\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*(?:°|degrees?\s*)F\s+"
    r"in\s+(?P<city>[A-Za-z\s.]+?)\s+"
    r"(?:on\s+)?(?P<date_text>[A-Za-z]+\s+\d{1,2}(?:,?\s*\d{4})?)",
    re.IGNORECASE,
)

# Generic fallback: looks for any combo of city-like words, temp, and date
_PATTERN_FALLBACK = re.compile(
    r"(?P<temp>\d+(?:\.\d+)?)\s*(?:°|degrees?\s*)F"
    r".*?(?:(?:on|by)\s+)?(?P<date_text>[A-Za-z]+\s+\d{1,2}(?:,?\s*\d{4})?|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)


def _resolve_city(raw: str) -> str | None:
    """Map a raw city string from a regex match to a canonical name.

    Returns None if the city is not recognised.
    """
    cleaned = raw.strip().rstrip(",").strip()
    key = cleaned.lower()
    if key in CITY_ALIASES:
        return CITY_ALIASES[key]
    # Try progressively shorter suffixes — handles leading junk words
    words = key.split()
    for start in range(len(words)):
        candidate = " ".join(words[start:])
        if candidate in CITY_ALIASES:
            return CITY_ALIASES[candidate]
    # If the raw string itself looks like a known canonical name, return it
    from config import CITY_COORDS
    if cleaned in CITY_COORDS or cleaned.title() in CITY_COORDS:
        return cleaned if cleaned in CITY_COORDS else cleaned.title()
    return None


def _parse_date(text: str) -> str | None:
    """Parse a date string into YYYY-MM-DD.

    Handles:
      - ISO format: 2026-04-18
      - Text format: April 17  /  Apr 17, 2026
    """
    text = text.strip()
    # ISO
    iso_match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso_match:
        return text[:10]
    # Text: "April 17" / "Apr 17, 2026"
    text_match = re.match(
        r"([A-Za-z]+)\s+(\d{1,2})(?:,?\s*(\d{4}))?", text
    )
    if text_match:
        month_str = text_match.group(1).lower()
        day = int(text_match.group(2))
        year = int(text_match.group(3)) if text_match.group(3) else datetime.now().year
        month = MONTH_MAP.get(month_str)
        if month is None:
            return None
        try:
            return f"{year:04d}-{month:02d}-{day:02d}"
        except ValueError:
            return None
    return None


def _extract_city_from_question(question: str) -> str | None:
    """Last-resort city extraction: scan the question for any known alias."""
    q_lower = question.lower()
    # Try longest aliases first so "new york city" beats "new york"
    for alias in sorted(CITY_ALIASES, key=len, reverse=True):
        if alias in q_lower:
            return CITY_ALIASES[alias]
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def parse_weather_contract(market) -> WeatherContract | None:
    """Parse a simmer-sdk Market object into a WeatherContract.

    Tries multiple regex patterns against `market.question`. Returns None if
    the question is not a recognisable weather/temperature contract.
    """
    question: str = getattr(market, "question", "")
    if not question:
        return None

    # Quick pre-filter: must mention temperature or °F/°C
    q_lower = question.lower()
    if not any(kw in q_lower for kw in ("temp", "°f", "°c", "degree", "fahrenheit", "celsius")):
        return None

    city: str | None = None
    temp_f: float | None = None
    date_str: str | None = None

    # --- Try structured patterns first ------------------------------------------------

    m = _PATTERN_KALSHI_CANONICAL.search(question)
    if m:
        city = _resolve_city(m.group("city"))
        temp_f = float(m.group("temp"))
        date_str = _parse_date(m.group("date_text"))

    if not (city and temp_f is not None and date_str):
        m = _PATTERN_SHORT.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            temp_f = float(m.group("temp"))
            date_str = _parse_date(m.group("date_iso"))

    if not (city and temp_f is not None and date_str):
        m = _PATTERN_INVERTED.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            temp_f = float(m.group("temp"))
            date_str = _parse_date(m.group("date_text"))

    if not (city and temp_f is not None and date_str):
        m = _PATTERN_FALLBACK.search(question)
        if m:
            temp_f = float(m.group("temp"))
            date_text = m.group("date_text")
            date_str = _parse_date(date_text)

    # --- Fallback city extraction if patterns matched temp/date but not city -----------
    if city is None:
        city = _extract_city_from_question(question)

    # Must have all three fields to produce a contract
    if city is None or temp_f is None or date_str is None:
        return None

    # --- Build WeatherContract --------------------------------------------------------
    prob = getattr(market, "current_probability", None) or 0.0
    yes_price = float(prob)
    no_price = round(1.0 - yes_price, 6)

    # Carry through the Polymarket URL if the market object has one
    polymarket_url = ""
    market_url = getattr(market, "url", "")
    if market_url and "polymarket.com" in market_url:
        polymarket_url = market_url

    return WeatherContract(
        market_id=str(getattr(market, "id", "")),
        question=question,
        city=city,
        threshold_f=temp_f,
        date=date_str,
        yes_price=yes_price,
        no_price=no_price,
        volume=0.0,  # simmer Market doesn't expose volume directly
        resolves_at=getattr(market, "resolves_at", "") or "",
        polymarket_url=polymarket_url,
    )


# ---------------------------------------------------------------------------
# CLOB-specific parser — handles all three Polymarket weather question formats
# ---------------------------------------------------------------------------

# "Will the highest temperature in {city} be between {lo}-{hi}°{unit} on {month} {day}?"
_PATTERN_CLOB_RANGE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"between\s+(?P<lo>\d+(?:\.\d+)?)\s*-\s*(?P<hi>\d+(?:\.\d+)?)\s*"
    r"°(?P<unit>[FC])\s+on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

# "Will the highest temperature in {city} be {temp}°{unit} or higher on {month} {day}?"
_PATTERN_CLOB_EXCEEDANCE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*°(?P<unit>[FC])\s+or\s+higher\s+"
    r"on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

# "Will the highest temperature in {city} be {temp}°{unit} on {month} {day}?"
_PATTERN_CLOB_EXACT = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*°(?P<unit>[FC])\s+on\s+"
    r"(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)


def parse_clob_weather_market(market_data: dict) -> WeatherContract | None:
    """Parse a raw CLOB sampling-markets dict into a WeatherContract.

    Handles the three Polymarket weather question formats:
      - "be X°F or higher" → exceedance
      - "be between X-Y°F" → range
      - "be X°C" → exact

    Converts °C to °F internally. Token IDs are extracted directly from the
    CLOB ``tokens`` array.
    """
    question = market_data.get("question", "")
    if not question:
        return None

    q_lower = question.lower()
    if "temperature" not in q_lower:
        return None

    city: str | None = None
    market_type: str = "exceedance"
    threshold_f: float = 0.0
    threshold_hi_f: float = 0.0
    date_str: str | None = None

    # --- Try range pattern first (most specific) ---
    m = _PATTERN_CLOB_RANGE.search(question)
    if m:
        city = _resolve_city(m.group("city"))
        unit = m.group("unit").upper()
        lo = float(m.group("lo"))
        hi = float(m.group("hi"))
        if unit == "C":
            lo, hi = _c_to_f(lo), _c_to_f(hi)
        threshold_f = lo
        threshold_hi_f = hi
        market_type = "range"
        date_str = _parse_date(m.group("date_text"))

    # --- Try exceedance pattern ---
    if not date_str:
        m = _PATTERN_CLOB_EXCEEDANCE.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            unit = m.group("unit").upper()
            temp = float(m.group("temp"))
            if unit == "C":
                temp = _c_to_f(temp)
            threshold_f = temp
            threshold_hi_f = 0.0
            market_type = "exceedance"
            date_str = _parse_date(m.group("date_text"))

    # --- Try exact pattern (least specific — must come last) ---
    if not date_str:
        m = _PATTERN_CLOB_EXACT.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            unit = m.group("unit").upper()
            temp = float(m.group("temp"))
            if unit == "C":
                # "exactly 30°C" → range [29.5°C, 30.5°C) in °F
                threshold_f = _c_to_f(temp - 0.5)
                threshold_hi_f = _c_to_f(temp + 0.5)
            else:
                # "exactly 86°F" → range [85.5, 86.5)
                threshold_f = temp - 0.5
                threshold_hi_f = temp + 0.5
            market_type = "exact"
            date_str = _parse_date(m.group("date_text"))

    if city is None or date_str is None:
        return None

    # --- Extract token IDs and prices from CLOB tokens array ---
    tokens = market_data.get("tokens", [])
    yes_token_id = ""
    no_token_id = ""
    yes_price = 0.0
    no_price = 0.0

    for tok in tokens:
        outcome = tok.get("outcome", "").lower()
        if outcome == "yes":
            yes_token_id = str(tok.get("token_id", ""))
            yes_price = float(tok.get("price", 0))
        elif outcome == "no":
            no_token_id = str(tok.get("token_id", ""))
            no_price = float(tok.get("price", 0))

    slug = market_data.get("market_slug", "")
    polymarket_url = f"https://polymarket.com/event/{slug}" if slug else ""

    return WeatherContract(
        market_id=market_data.get("condition_id", ""),
        question=question,
        city=city,
        threshold_f=round(threshold_f, 2),
        date=date_str,
        yes_price=yes_price,
        no_price=no_price,
        volume=0.0,
        resolves_at=market_data.get("end_date_iso", ""),
        market_type=market_type,
        threshold_hi_f=round(threshold_hi_f, 2),
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        polymarket_url=polymarket_url,
    )


def discover_clob_weather_contracts() -> list[WeatherContract]:
    """Discover weather contracts directly from the Polymarket CLOB API.

    Paginates through ``clob.polymarket.com/sampling-markets``, filters for
    active weather markets, and parses each into a WeatherContract with
    token IDs already populated (no Gamma API needed).

    Returns contracts sorted by date (soonest first).
    """
    contracts: list[WeatherContract] = []
    seen_ids: set[str] = set()
    cursor = ""
    pages = 0
    max_pages = 25  # safety limit

    while pages < max_pages:
        params: dict[str, str] = {}
        if cursor:
            params["next_cursor"] = cursor

        try:
            resp = httpx.get(CLOB_SAMPLING_URL, params=params, timeout=10.0)
            if resp.status_code != 200:
                logger.debug("CLOB sampling-markets returned %d (end of pagination)", resp.status_code)
                break
            data = resp.json()
        except Exception:
            logger.warning("CLOB sampling-markets request failed", exc_info=True)
            break

        markets = data.get("data", [])
        if not markets:
            break

        for m in markets:
            # Quick filter: only active, unclosed markets mentioning temperature
            if not m.get("active") or m.get("closed"):
                continue
            q = m.get("question", "").lower()
            if "temperature" not in q:
                continue

            cond_id = m.get("condition_id", "")
            if cond_id in seen_ids:
                continue

            contract = parse_clob_weather_market(m)
            if contract is not None:
                seen_ids.add(cond_id)
                contracts.append(contract)

        pages += 1
        cursor = data.get("next_cursor", "")
        if not cursor:
            break

    contracts.sort(key=lambda c: (c.date, c.city))
    logger.info("CLOB discovery: %d weather contracts from %d pages", len(contracts), pages)
    return contracts


@functools.lru_cache(maxsize=256)
def fetch_token_ids(polymarket_url: str) -> tuple[str, str] | None:
    """Fetch CLOB token IDs for a Polymarket market via the Gamma API.

    Extracts the event slug from the URL and queries
    ``https://gamma-api.polymarket.com/events?slug={slug}`` to retrieve the
    ``clobTokenIds`` for the first market in the event.

    Returns ``(yes_token_id, no_token_id)`` or *None* if the request fails or
    the response cannot be parsed.
    """
    try:
        # Extract slug — URL pattern: https://polymarket.com/event/<slug>
        slug_match = re.search(r"/event/([^/?#]+)", polymarket_url)
        if not slug_match:
            logger.warning("Could not extract slug from URL: %s", polymarket_url)
            return None
        slug = slug_match.group(1)

        resp = httpx.get(
            "https://gamma-api.polymarket.com/events",
            params={"slug": slug},
            timeout=6.0,
        )
        resp.raise_for_status()
        data = resp.json()

        # Response is a list of events; take the first one
        if not data or not isinstance(data, list):
            logger.warning("Gamma API returned empty/unexpected data for slug=%s", slug)
            return None

        markets = data[0].get("markets", [])
        if not markets:
            logger.warning("No markets found in Gamma API response for slug=%s", slug)
            return None

        clob_ids = markets[0].get("clobTokenIds")
        if not clob_ids or len(clob_ids) < 2:
            logger.warning("clobTokenIds missing or incomplete for slug=%s", slug)
            return None

        return (clob_ids[0], clob_ids[1])

    except Exception:
        logger.warning("fetch_token_ids failed for %s", polymarket_url, exc_info=True)
        return None


def enrich_with_token_ids(contracts: list[WeatherContract]) -> list[WeatherContract]:
    """Enrich contracts that have a polymarket_url with CLOB token IDs.

    Calls :func:`fetch_token_ids` for each contract that has a
    ``polymarket_url`` set and populates ``yes_token_id`` / ``no_token_id``.
    Failures are logged but never raise.

    Returns the same list (mutated in-place) for convenience.
    """
    for contract in contracts:
        if not contract.polymarket_url:
            continue
        try:
            result = fetch_token_ids(contract.polymarket_url)
            if result is not None:
                contract.yes_token_id, contract.no_token_id = result
                logger.debug(
                    "Token IDs for %s: YES=%s NO=%s",
                    contract.market_id, contract.yes_token_id, contract.no_token_id,
                )
        except Exception:
            logger.warning(
                "Failed to enrich token IDs for %s", contract.market_id, exc_info=True,
            )
    return contracts


def discover_weather_contracts(
    client: SimmerClient,
    min_volume: float = 10000,
) -> list[WeatherContract]:
    """Discover weather contracts already available on Simmer.

    Searches with multiple weather-related queries via ``client.find_markets``
    and ``client.list_importable_markets``, parses each result, deduplicates by
    market_id, and returns sorted by date (soonest first).
    """
    seen_ids: set[str] = set()
    contracts: list[WeatherContract] = []

    # --- 1. Search on-platform markets via find_markets --------------
    for query in SEARCH_QUERIES:
        try:
            markets = client.find_markets(query)
        except Exception:
            logger.warning("find_markets failed for query=%r", query, exc_info=True)
            continue
        for market in markets:
            if market.status != "active":
                continue
            mid = str(market.id)
            if mid in seen_ids:
                continue
            contract = parse_weather_contract(market)
            if contract is not None:
                seen_ids.add(mid)
                contracts.append(contract)

    # --- 2. Search importable (external) markets ----------------------
    for query in SEARCH_QUERIES:
        try:
            importable = client.list_importable_markets(
                min_volume=min_volume,
                limit=50,
                q=query,
            )
        except Exception:
            logger.warning("list_importable_markets failed for query=%r", query, exc_info=True)
            continue
        for item in importable:
            # importable items are plain dicts, not Market objects. Build a
            # lightweight shim so parse_weather_contract can work on them.
            mid = item.get("condition_id") or item.get("ticker") or ""
            if mid in seen_ids:
                continue
            shim = _ImportableShim(item)
            contract = parse_weather_contract(shim)
            if contract is not None:
                # Override market_id with something more useful if available
                contract.market_id = mid or contract.market_id
                # Populate volume from the external data
                contract.volume = float(item.get("volume_24h", 0))
                seen_ids.add(mid)
                contracts.append(contract)

    # --- 3. Sort by date (soonest first) then by city -----------------
    contracts.sort(key=lambda c: (c.date, c.city))

    logger.info("Discovered %d weather contracts", len(contracts))
    return contracts


def import_and_discover(
    client: SimmerClient,
    min_volume: float = 10000,
) -> list[WeatherContract]:
    """Import external weather markets, then discover all available contracts.

    1. Finds importable weather markets on Kalshi/Polymarket.
    2. Attempts to import each one (Kalshi events via import_kalshi_event,
       Polymarket via import_market).
    3. Runs discover_weather_contracts to collect everything.
    """
    # --- Phase 1: import external weather markets --------------------------
    imported_count = 0
    for query in SEARCH_QUERIES:
        try:
            importable = client.list_importable_markets(
                min_volume=min_volume,
                limit=50,
                q=query,
            )
        except Exception:
            logger.warning("list_importable_markets failed for query=%r", query, exc_info=True)
            continue

        for item in importable:
            question = item.get("question", "").lower()
            # Only import if the item looks weather-related
            if not any(kw in question for kw in ("temp", "°f", "degree", "fahrenheit", "weather")):
                continue

            try:
                venue = item.get("venue", "")
                ticker = item.get("ticker", "")
                url = item.get("url", "")

                # Kalshi events: extract event ticker from the ticker or URL
                if venue == "kalshi" and ticker:
                    # Kalshi tickers like "KXHIGHNY-26APR17-B80" — event is
                    # everything before the last segment (bracket).  But
                    # import_kalshi_event wants the event ticker, which is
                    # typically the first two dash-segments.
                    event_ticker = _extract_kalshi_event_ticker(ticker)
                    if event_ticker:
                        result = client.import_kalshi_event(event_ticker)
                        n = result.get("markets_imported", 0)
                        imported_count += n
                        logger.info(
                            "Imported Kalshi event %s: %d markets",
                            event_ticker, n,
                        )
                        continue

                if url:
                    client.import_market(url)
                    imported_count += 1
                    logger.info("Imported market from %s", url)

            except Exception:
                # Import failures are expected (duplicates, rate limits, etc.)
                logger.debug("Import failed for %r", item.get("question", ""), exc_info=True)

    logger.info("Imported %d new weather markets", imported_count)

    # --- Phase 2: discover everything now on Simmer -------------------------
    return discover_weather_contracts(client, min_volume=min_volume)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _ImportableShim:
    """Minimal shim so importable dicts can be passed to parse_weather_contract."""

    def __init__(self, data: dict):
        self.id = data.get("condition_id") or data.get("ticker") or ""
        self.question = data.get("question", "")
        self.current_probability = data.get("current_price", 0.0)
        self.resolves_at = data.get("resolves_at", "")
        self.status = "active"
        self.url = data.get("url", "")


def _extract_kalshi_event_ticker(ticker: str) -> str | None:
    """Extract the Kalshi *event* ticker from a market ticker.

    Kalshi market tickers look like ``KXHIGHNY-26APR17-B80``.  The event
    ticker is the first two dash-delimited segments: ``KXHIGHNY-26APR17``.
    Lowercase versions like ``kxhightnola-26apr01-T65`` also occur.

    Returns None if the ticker doesn't look like a Kalshi weather event.
    """
    if not ticker:
        return None
    parts = ticker.split("-")
    if len(parts) < 2:
        return None
    # Sanity check: first part should start with KX or kx (Kalshi weather prefix)
    prefix = parts[0].upper()
    if not prefix.startswith("KX"):
        return None
    return f"{parts[0]}-{parts[1]}"
