#!/usr/bin/env python3
"""Bulk historical backtest: score our model against all resolved Polymarket weather markets.

Iterates over every city x date combination from Feb 3 - Apr 19, 2026,
fetches market data from Polymarket's Gamma Events API and CLOB API,
retrieves the actual observed temperature from Open-Meteo Archive, and
computes what probability our model would have assigned given the actual
temperature (testing the probability model, not forecast accuracy).

Usage:
    python historical_backtest.py
    python historical_backtest.py --start-date 2026-03-01 --end-date 2026-03-31
    python historical_backtest.py --cities NYC,LA,Chicago
    python historical_backtest.py --score-only
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from functools import partial
from math import erf, sqrt
from pathlib import Path

import httpx

from config import CITY_BIAS_F, CITY_COORDS, CITY_TIERS

# Force unbuffered output
print = partial(print, flush=True)  # type: ignore

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STATE_DIR = Path(__file__).parent / "state"
OUTPUT_FILE = STATE_DIR / "historical_backtest.jsonl"

GAMMA_EVENTS_API = "https://gamma-api.polymarket.com/events"
CLOB_MARKET_URL = "https://clob.polymarket.com/markets"
ARCHIVE_API = "https://archive-api.open-meteo.com/v1/archive"

GAMMA_DELAY = 0.5   # seconds between Gamma API calls
CLOB_DELAY = 0.2    # seconds between CLOB API calls
HTTP_TIMEOUT = 15.0

TAKER_FEE = 0.02    # Polymarket taker fee
MIN_EDGE = 0.15     # from config defaults
SIGMA_FLOOR = 2.5   # empirical error floor (deg F) -- matches noaa.py

# ---------------------------------------------------------------------------
# City name -> Polymarket URL slug component
# Polymarket slugs: "highest-temperature-in-{slug}-on-{month}-{day}-{year}"
# ---------------------------------------------------------------------------
CITY_TO_SLUG: dict[str, str] = {
    # US cities
    "NYC":           "nyc",
    "Miami":         "miami",
    "LA":            "los-angeles",
    "Chicago":       "chicago",
    "Denver":        "denver",
    "Atlanta":       "atlanta",
    "Dallas":        "dallas",
    "Phoenix":       "phoenix",
    "Seattle":       "seattle",
    "Houston":       "houston",
    "San Francisco": "san-francisco",
    "Boston":        "boston",
    "Austin":        "austin",
    # International cities
    "Auckland":      "auckland",
    "Beijing":       "beijing",
    "Busan":         "busan",
    "Chengdu":       "chengdu",
    "Chongqing":     "chongqing",
    "Guangzhou":     "guangzhou",
    "Hong Kong":     "hong-kong",
    "Jakarta":       "jakarta",
    "Karachi":       "karachi",
    "Kuala Lumpur":  "kuala-lumpur",
    "London":        "london",
    "Lucknow":       "lucknow",
    "Manila":        "manila",
    "Paris":         "paris",
    "Seoul":         "seoul",
    "Shanghai":      "shanghai",
    "Shenzhen":      "shenzhen",
    "Singapore":     "singapore",
    "Taipei":        "taipei",
    "Tokyo":         "tokyo",
    "Toronto":       "toronto",
    "Wuhan":         "wuhan",
}

MONTH_NAMES = {
    1: "january", 2: "february", 3: "march", 4: "april",
    5: "may", 6: "june", 7: "july", 8: "august",
    9: "september", 10: "october", 11: "november", 12: "december",
}


# ---------------------------------------------------------------------------
# Regex patterns for parsing Polymarket market questions
# (mirrors scanner.py patterns)
# ---------------------------------------------------------------------------

_PAT_RANGE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"between\s+(?P<lo>\d+(?:\.\d+)?)\s*-\s*(?P<hi>\d+(?:\.\d+)?)\s*"
    r"[°](?P<unit>[FC])\s+on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

_PAT_EXCEEDANCE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*[°](?P<unit>[FC])\s+or\s+higher\s+"
    r"on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

_PAT_EXACT = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*[°](?P<unit>[FC])\s+on\s+"
    r"(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)


def _c_to_f(celsius: float) -> float:
    return celsius * 9.0 / 5.0 + 32.0


# ---------------------------------------------------------------------------
# Gaussian model probability (using actual temp as mean)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float, mu: float, sigma: float) -> float:
    """Normal CDF evaluated at x with given mu and sigma."""
    return 0.5 * (1.0 + erf((x - mu) / (sigma * sqrt(2.0))))


def model_prob_exceedance(actual_f: float, threshold_f: float, sigma: float = SIGMA_FLOOR) -> float:
    """P(T >= threshold) using Gaussian with mean=actual_f."""
    return 1.0 - _norm_cdf(threshold_f, actual_f, sigma)


def model_prob_range(actual_f: float, lo_f: float, hi_f: float, sigma: float = SIGMA_FLOOR) -> float:
    """P(lo <= T < hi) using Gaussian with mean=actual_f."""
    return _norm_cdf(hi_f, actual_f, sigma) - _norm_cdf(lo_f, actual_f, sigma)


def model_prob_exact(actual_f: float, center_f: float, sigma: float = SIGMA_FLOOR) -> float:
    """P(center-0.5 <= T < center+0.5) using Gaussian with mean=actual_f."""
    return model_prob_range(actual_f, center_f - 0.5, center_f + 0.5, sigma)


# ---------------------------------------------------------------------------
# Market question parsing
# ---------------------------------------------------------------------------


def parse_market_question(question: str) -> dict | None:
    """Parse a Polymarket weather market question.

    Returns dict with: market_type, threshold_f, threshold_upper_f
    or None if unparsable.
    """
    # Try range first (most specific)
    m = _PAT_RANGE.search(question)
    if m:
        lo = float(m.group("lo"))
        hi = float(m.group("hi"))
        unit = m.group("unit").upper()
        if unit == "C":
            lo, hi = _c_to_f(lo), _c_to_f(hi)
        return {
            "market_type": "range",
            "threshold_f": round(lo, 2),
            "threshold_upper_f": round(hi, 2),
        }

    # Try exceedance
    m = _PAT_EXCEEDANCE.search(question)
    if m:
        temp = float(m.group("temp"))
        unit = m.group("unit").upper()
        if unit == "C":
            temp = _c_to_f(temp)
        return {
            "market_type": "exceedance",
            "threshold_f": round(temp, 2),
            "threshold_upper_f": None,
        }

    # Try exact (must be last -- least specific)
    m = _PAT_EXACT.search(question)
    if m:
        temp = float(m.group("temp"))
        unit = m.group("unit").upper()
        if unit == "C":
            lo = _c_to_f(temp - 0.5)
            hi = _c_to_f(temp + 0.5)
        else:
            lo = temp - 0.5
            hi = temp + 0.5
        return {
            "market_type": "exact",
            "threshold_f": round(lo, 2),
            "threshold_upper_f": round(hi, 2),
        }

    return None


# ---------------------------------------------------------------------------
# Slug builder
# ---------------------------------------------------------------------------


def build_slug(city_slug: str, target_date: date) -> str:
    """Build a Polymarket event slug for a city/date."""
    month_name = MONTH_NAMES[target_date.month]
    return f"highest-temperature-in-{city_slug}-on-{month_name}-{target_date.day}-{target_date.year}"


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------


def fetch_gamma_event(client: httpx.Client, slug: str) -> dict | None:
    """Fetch event data from Gamma Events API by slug.

    Returns the event dict (with 'markets' list), or None on failure.
    """
    try:
        resp = client.get(GAMMA_EVENTS_API, params={"slug": slug})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        # Gamma returns a list of events; take first match
        if isinstance(data, list):
            return data[0] if data else None
        return data
    except httpx.HTTPStatusError as exc:
        logger.debug("Gamma API HTTP %d for slug=%s", exc.response.status_code, slug)
        return None
    except Exception as exc:
        logger.debug("Gamma API error for slug=%s: %s", slug, exc)
        return None


def fetch_clob_resolution(client: httpx.Client, condition_id: str) -> dict | None:
    """Fetch resolution status from CLOB API.

    Returns dict with 'resolved', 'closed', 'winner' keys, or None on error.
    """
    try:
        resp = client.get(f"{CLOB_MARKET_URL}/{condition_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.debug("CLOB API error for %s: %s", condition_id[:20], exc)
        return None

    closed = data.get("closed", False)
    tokens = data.get("tokens", [])
    winning_token = next((t for t in tokens if t.get("winner")), None)

    return {
        "resolved": closed and winning_token is not None,
        "closed": closed,
        "winner": winning_token["outcome"] if winning_token else None,
    }


def fetch_actual_temperature(
    client: httpx.Client,
    lat: float,
    lon: float,
    target_date: date,
) -> float | None:
    """Fetch observed daily max from Open-Meteo Archive API (Fahrenheit)."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": target_date.isoformat(),
        "end_date": target_date.isoformat(),
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
    }
    try:
        resp = client.get(ARCHIVE_API, params=params)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.debug("Archive API failed for (%.2f, %.2f) on %s: %s", lat, lon, target_date, exc)
        return None

    daily = data.get("daily", {})
    temps = daily.get("temperature_2m_max", [])
    if temps and temps[0] is not None:
        return float(temps[0])
    return None


# ---------------------------------------------------------------------------
# Edge / trade simulation
# ---------------------------------------------------------------------------


def compute_edge_and_trade(
    model_prob_yes: float,
    yes_price: float,
    no_price: float,
    market_type: str,
) -> dict:
    """Compute edge and simulated trade decision.

    Mirrors strategy.py logic: pick side with larger edge, apply YES premium,
    block YES on exact markets.
    """
    yes_edge = model_prob_yes - yes_price
    no_edge = (1.0 - model_prob_yes) - no_price

    # Exact markets: only NO side allowed (strategy.py rule)
    if market_type == "exact":
        if no_edge >= MIN_EDGE:
            return {"would_trade": True, "trade_side": "NO", "edge": round(no_edge, 4)}
        return {"would_trade": False, "trade_side": None, "edge": round(max(yes_edge, no_edge), 4)}

    # YES-side edge premium (10 cents extra required -- strategy.py)
    YES_EDGE_PREMIUM = 0.10

    # Pick side with larger edge
    if yes_edge >= no_edge:
        side = "YES"
        edge = yes_edge
    else:
        side = "NO"
        edge = no_edge

    # Apply YES premium
    if side == "YES" and edge < MIN_EDGE + YES_EDGE_PREMIUM:
        # Try NO as fallback
        if no_edge >= MIN_EDGE:
            side = "NO"
            edge = no_edge
        else:
            return {"would_trade": False, "trade_side": None, "edge": round(edge, 4)}

    if edge < MIN_EDGE:
        return {"would_trade": False, "trade_side": None, "edge": round(edge, 4)}

    # Skip extreme prices (min_market_price = 0.08)
    market_price = yes_price if side == "YES" else no_price
    if market_price < 0.08:
        return {"would_trade": False, "trade_side": None, "edge": round(edge, 4)}

    return {"would_trade": True, "trade_side": side, "edge": round(edge, 4)}


def compute_simulated_pnl(
    trade_side: str | None,
    resolution: str | None,
    market_price: float,
    position_usd: float = 10.0,
) -> float | None:
    """Compute simulated P&L for a flat bet.

    Returns P&L after 2% taker fee, or None if no trade / unresolved.
    """
    if trade_side is None or resolution is None:
        return None

    won = (trade_side == resolution)
    fee = position_usd * TAKER_FEE

    if won:
        shares = position_usd / market_price
        pnl = shares * (1.0 - market_price) - fee
    else:
        pnl = -position_usd - fee

    return round(pnl, 4)


# ---------------------------------------------------------------------------
# Resume support
# ---------------------------------------------------------------------------


def load_existing_slugs(output_path: Path) -> set[str]:
    """Load slugs already processed from the output file.

    We use the (slug, condition_id) pair as the unique key, but for the
    coarse-grained slug-level skip (to avoid re-querying Gamma for the
    same event), we track just slugs where ALL child markets are done.
    """
    if not output_path.exists():
        return set()

    # Count how many records per slug
    slug_records: dict[str, int] = {}
    for line in output_path.read_text().strip().split("\n"):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            slug = rec.get("slug", "")
            if slug:
                slug_records[slug] = slug_records.get(slug, 0) + 1
        except json.JSONDecodeError:
            continue

    # A slug is "done" if it has at least 1 record (we processed the event)
    return set(slug_records.keys())


def load_existing_condition_ids(output_path: Path) -> set[str]:
    """Load condition_ids already in the output file for per-market dedup."""
    if not output_path.exists():
        return set()
    ids: set[str] = set()
    for line in output_path.read_text().strip().split("\n"):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            cid = rec.get("condition_id", "")
            if cid:
                ids.add(cid)
        except json.JSONDecodeError:
            continue
    return ids


def append_record(output_path: Path, record: dict) -> None:
    """Append one JSON record to the output JSONL file."""
    with open(output_path, "a") as f:
        f.write(json.dumps(record) + "\n")


# ---------------------------------------------------------------------------
# Main backtest loop
# ---------------------------------------------------------------------------


def run_historical_backtest(
    start_date: date,
    end_date: date,
    cities: list[str] | None = None,
) -> None:
    """Run the full historical backtest over city x date combinations."""

    STATE_DIR.mkdir(exist_ok=True)

    # Determine city list
    if cities:
        city_list = [c for c in cities if c in CITY_TO_SLUG]
        missing = [c for c in cities if c not in CITY_TO_SLUG]
        if missing:
            logger.warning("Unknown cities (skipping): %s", missing)
        if not city_list:
            print("No valid cities specified. Available: " + ", ".join(sorted(CITY_TO_SLUG)))
            return
    else:
        city_list = list(CITY_TO_SLUG.keys())

    # Build date range
    dates: list[date] = []
    d = start_date
    while d <= end_date:
        dates.append(d)
        d += timedelta(days=1)

    total_combos = len(city_list) * len(dates)
    logger.info(
        "Historical backtest: %d cities x %d dates = %d slug lookups",
        len(city_list), len(dates), total_combos,
    )

    # Load existing results for resume
    existing_slugs = load_existing_slugs(OUTPUT_FILE)
    existing_cids = load_existing_condition_ids(OUTPUT_FILE)
    if existing_slugs:
        logger.info("Resuming: %d event slugs already processed (%d market records)",
                     len(existing_slugs), len(existing_cids))

    # Shared HTTP client with connection pooling
    client = httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=True)

    # Cache actual temperatures per (city, date_str) to avoid redundant archive calls
    actual_temp_cache: dict[tuple[str, str], float | None] = {}

    # Counters
    events_found = 0
    events_missing = 0
    events_skipped = 0
    markets_total = 0
    markets_resolved = 0
    markets_unresolved = 0
    markets_skipped_dedup = 0
    markets_parse_failed = 0
    archive_fetches = 0

    combo_idx = 0

    for city in city_list:
        city_slug = CITY_TO_SLUG[city]
        lat, lon = CITY_COORDS[city]

        for target_date in dates:
            combo_idx += 1
            slug = build_slug(city_slug, target_date)
            date_str = target_date.isoformat()

            # Progress logging
            if combo_idx % 100 == 0 or combo_idx == 1:
                logger.info(
                    "Progress: %d/%d (%.0f%%) | events=%d found, %d missing, %d skipped | "
                    "markets=%d resolved, %d unresolved -- %s %s",
                    combo_idx, total_combos, 100 * combo_idx / total_combos,
                    events_found, events_missing, events_skipped,
                    markets_resolved, markets_unresolved,
                    city, date_str,
                )

            # Resume: skip if this slug was already fully processed
            if slug in existing_slugs:
                events_skipped += 1
                continue

            # Fetch event from Gamma Events API
            event = fetch_gamma_event(client, slug)
            time.sleep(GAMMA_DELAY)

            if event is None:
                events_missing += 1
                continue

            events_found += 1

            # Extract child markets from the event
            child_markets = event.get("markets", [])
            if not child_markets:
                logger.debug("Event has no child markets: %s", slug)
                continue

            # Fetch actual temperature once per city/date (cached)
            cache_key = (city, date_str)
            if cache_key not in actual_temp_cache:
                actual_temp_cache[cache_key] = fetch_actual_temperature(
                    client, lat, lon, target_date,
                )
                archive_fetches += 1

            actual_temp = actual_temp_cache[cache_key]

            # Process each child market
            for mkt in child_markets:
                condition_id = mkt.get("conditionId", "") or mkt.get("condition_id", "")
                question = mkt.get("question", "")

                if not condition_id or not question:
                    continue

                # Per-market dedup
                if condition_id in existing_cids:
                    markets_skipped_dedup += 1
                    continue

                markets_total += 1

                # Parse market question to extract type and thresholds
                parsed = parse_market_question(question)
                if parsed is None:
                    markets_parse_failed += 1
                    logger.debug("Could not parse question: %s", question[:80])
                    continue

                market_type = parsed["market_type"]
                threshold_f = parsed["threshold_f"]
                threshold_upper_f = parsed["threshold_upper_f"]

                # Extract YES/NO prices from Gamma event data
                outcome_prices_raw = mkt.get("outcomePrices", "")
                yes_price = 0.5
                no_price = 0.5

                if outcome_prices_raw:
                    try:
                        if isinstance(outcome_prices_raw, str):
                            prices = json.loads(outcome_prices_raw)
                        else:
                            prices = outcome_prices_raw
                        if len(prices) >= 2:
                            yes_price = float(prices[0])
                            no_price = float(prices[1])
                    except (json.JSONDecodeError, ValueError, IndexError):
                        pass

                # Fetch resolution from CLOB API
                resolution_data = fetch_clob_resolution(client, condition_id)
                time.sleep(CLOB_DELAY)

                resolution: str | None = None
                if resolution_data and resolution_data["resolved"]:
                    resolution = resolution_data["winner"]  # "Yes" or "No"
                    markets_resolved += 1
                else:
                    markets_unresolved += 1

                # Compute model probability using actual temperature + Gaussian CDF
                model_prob_yes: float | None = None
                if actual_temp is not None:
                    if market_type == "exceedance":
                        model_prob_yes = model_prob_exceedance(actual_temp, threshold_f)
                    elif market_type == "range":
                        model_prob_yes = model_prob_range(actual_temp, threshold_f, threshold_upper_f)
                    elif market_type == "exact":
                        center = (threshold_f + threshold_upper_f) / 2.0
                        model_prob_yes = model_prob_exact(actual_temp, center)

                # Compute edge and simulated trade decision
                trade_info: dict = {"would_trade": False, "trade_side": None, "edge": 0.0}
                if model_prob_yes is not None:
                    trade_info = compute_edge_and_trade(
                        model_prob_yes, yes_price, no_price, market_type,
                    )

                # Compute simulated P&L
                sim_pnl: float | None = None
                if trade_info["would_trade"] and resolution is not None:
                    trade_side = trade_info["trade_side"]
                    mkt_price = yes_price if trade_side == "YES" else no_price
                    sim_pnl = compute_simulated_pnl(trade_side, resolution, mkt_price)

                # Build output record
                record = {
                    "city": city,
                    "date": date_str,
                    "slug": slug,
                    "market_question": question,
                    "market_type": market_type,
                    "threshold_f": threshold_f,
                    "threshold_upper_f": threshold_upper_f,
                    "yes_price": round(yes_price, 4),
                    "no_price": round(no_price, 4),
                    "model_prob_yes": round(model_prob_yes, 4) if model_prob_yes is not None else None,
                    "actual_temp_f": round(actual_temp, 1) if actual_temp is not None else None,
                    "resolution": resolution,
                    "condition_id": condition_id,
                    "would_trade": trade_info["would_trade"],
                    "trade_side": trade_info["trade_side"],
                    "edge": trade_info["edge"],
                    "simulated_pnl": sim_pnl,
                }

                append_record(OUTPUT_FILE, record)

    client.close()

    # Print collection summary
    logger.info("Data collection complete.")
    logger.info(
        "Events: %d found, %d missing, %d skipped (resume)",
        events_found, events_missing, events_skipped,
    )
    logger.info(
        "Markets: %d new (%d resolved, %d unresolved), %d skipped (dedup), %d parse failures",
        markets_total, markets_resolved, markets_unresolved,
        markets_skipped_dedup, markets_parse_failed,
    )
    logger.info("Archive temperature fetches: %d", archive_fetches)

    # Print scoring report
    print_summary_report()


# ---------------------------------------------------------------------------
# Summary / scoring
# ---------------------------------------------------------------------------


def _load_records() -> list[dict]:
    """Load all records from the output JSONL file."""
    if not OUTPUT_FILE.exists():
        return []
    records: list[dict] = []
    for line in OUTPUT_FILE.read_text().strip().split("\n"):
        if line.strip():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def print_summary_report() -> None:
    """Load all records from output file and print comprehensive stats."""

    records = _load_records()
    if not records:
        print("\nNo records to score.")
        return

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    # Basic counts
    total = len(records)
    resolved = [r for r in records if r.get("resolution") is not None]
    unresolved = [r for r in records if r.get("resolution") is None]
    has_model = [r for r in records if r.get("model_prob_yes") is not None]
    would_trade = [r for r in records if r.get("would_trade")]
    traded_resolved = [r for r in would_trade if r.get("resolution") is not None]

    print(f"\n{'='*70}")
    print(f"  HISTORICAL BACKTEST REPORT  [{ts}]")
    print(f"  Resolution source: Polymarket CLOB (ground truth)")
    print(f"{'='*70}")
    print(f"  Total markets:     {total}")
    print(f"  Resolved:          {len(resolved)}")
    print(f"  Unresolved:        {len(unresolved)}")
    print(f"  With model prob:   {len(has_model)}")
    print(f"  Would trade:       {len(would_trade)}")
    print(f"  Traded & resolved: {len(traded_resolved)}")

    # Unique city-dates
    all_city_dates = {(r["city"], r["date"]) for r in records}
    resolved_city_dates = {(r["city"], r["date"]) for r in resolved}
    print(f"  Unique city-dates: {len(all_city_dates)} total, {len(resolved_city_dates)} resolved")

    # Date range
    all_dates = sorted({r["date"] for r in records})
    if all_dates:
        print(f"  Date range:        {all_dates[0]} to {all_dates[-1]}")

    # --- Per-city breakdown ---
    city_counts: dict[str, dict] = {}
    for r in records:
        city = r["city"]
        if city not in city_counts:
            city_counts[city] = {"total": 0, "resolved": 0, "traded": 0}
        city_counts[city]["total"] += 1
        if r.get("resolution") is not None:
            city_counts[city]["resolved"] += 1
        if r.get("would_trade"):
            city_counts[city]["traded"] += 1

    print(f"\n  --- Per-City Breakdown ---")
    print(f"  {'City':<18s} {'Total':>6s} {'Resolved':>9s} {'Traded':>7s}")
    for city in sorted(city_counts, key=lambda c: city_counts[c]["total"], reverse=True):
        cc = city_counts[city]
        print(f"  {city:<18s} {cc['total']:>6d} {cc['resolved']:>9d} {cc['traded']:>7d}")

    # --- Per-type breakdown ---
    type_counts: dict[str, dict] = {}
    for r in records:
        mt = r.get("market_type", "unknown")
        if mt not in type_counts:
            type_counts[mt] = {"total": 0, "resolved": 0, "traded": 0}
        type_counts[mt]["total"] += 1
        if r.get("resolution") is not None:
            type_counts[mt]["resolved"] += 1
        if r.get("would_trade"):
            type_counts[mt]["traded"] += 1

    print(f"\n  --- Per-Type Breakdown ---")
    print(f"  {'Type':<14s} {'Total':>6s} {'Resolved':>9s} {'Traded':>7s}")
    for mt in sorted(type_counts):
        tc = type_counts[mt]
        print(f"  {mt:<14s} {tc['total']:>6d} {tc['resolved']:>9d} {tc['traded']:>7d}")

    # --- YES vs NO resolution rates ---
    yes_wins = sum(1 for r in resolved if r["resolution"] == "Yes")
    no_wins = sum(1 for r in resolved if r["resolution"] == "No")
    if resolved:
        print(f"\n  Resolution outcomes: YES={yes_wins} ({yes_wins/len(resolved):.0%}), "
              f"NO={no_wins} ({no_wins/len(resolved):.0%})")

    # --- Brier Scores ---
    model_brier_scores: list[float] = []
    market_brier_scores: list[float] = []

    for r in resolved:
        if r.get("model_prob_yes") is None:
            continue

        actual_yes = 1.0 if r["resolution"] == "Yes" else 0.0
        model_p = r["model_prob_yes"]
        market_p = r["yes_price"]

        model_brier_scores.append((model_p - actual_yes) ** 2)
        market_brier_scores.append((market_p - actual_yes) ** 2)

    if model_brier_scores:
        model_brier = sum(model_brier_scores) / len(model_brier_scores)
        market_brier = sum(market_brier_scores) / len(market_brier_scores)

        print(f"\n  --- Brier Scores (lower = better, random = 0.25) ---")
        print(f"  Model Brier:  {model_brier:.4f}  (n={len(model_brier_scores)})")
        print(f"  Market Brier: {market_brier:.4f}")
        delta = market_brier - model_brier
        better = "MODEL wins" if delta > 0 else "MARKET wins"
        print(f"  Alpha test:   {better} (delta={delta:+.4f})")

        # Per-type Brier
        print(f"\n  --- Brier by Market Type ---")
        for mt in sorted(type_counts):
            type_resolved = [r for r in resolved
                             if r.get("market_type") == mt and r.get("model_prob_yes") is not None]
            if not type_resolved:
                continue
            type_model_b = []
            type_mkt_b = []
            for r in type_resolved:
                actual = 1.0 if r["resolution"] == "Yes" else 0.0
                type_model_b.append((r["model_prob_yes"] - actual) ** 2)
                type_mkt_b.append((r["yes_price"] - actual) ** 2)
            mb = sum(type_model_b) / len(type_model_b)
            mkb = sum(type_mkt_b) / len(type_mkt_b)
            print(f"  {mt:<12s}: model={mb:.4f}  market={mkb:.4f}  delta={mkb-mb:+.4f}  (n={len(type_resolved)})")

    # --- Simulated P&L ---
    pnl_records = [r for r in traded_resolved if r.get("simulated_pnl") is not None]
    if pnl_records:
        total_pnl = sum(r["simulated_pnl"] for r in pnl_records)
        wins = sum(1 for r in pnl_records if r["simulated_pnl"] > 0)
        losses = sum(1 for r in pnl_records if r["simulated_pnl"] <= 0)

        print(f"\n  --- Simulated P&L ($10 flat bets, {TAKER_FEE:.0%} fee) ---")
        print(f"  Trades:    {len(pnl_records)} ({wins}W / {losses}L)")
        if pnl_records:
            print(f"  Win rate:  {wins / len(pnl_records):.1%}")
        print(f"  Total P&L: ${total_pnl:+.2f}")
        if pnl_records:
            print(f"  Avg P&L:   ${total_pnl / len(pnl_records):+.2f} per trade")

        # Excluding best trade (robustness check)
        if len(pnl_records) >= 2:
            pnls_sorted = sorted(r["simulated_pnl"] for r in pnl_records)
            pnl_excl_best = sum(pnls_sorted[:-1])
            print(f"  P&L excl best: ${pnl_excl_best:+.2f}")

        # YES vs NO side breakdown
        yes_trades = [r for r in pnl_records if r.get("trade_side") == "YES"]
        no_trades = [r for r in pnl_records if r.get("trade_side") == "NO"]

        print(f"\n  --- Side Breakdown ---")
        if yes_trades:
            yes_pnl = sum(r["simulated_pnl"] for r in yes_trades)
            yes_wins = sum(1 for r in yes_trades if r["simulated_pnl"] > 0)
            print(f"  YES: {len(yes_trades)} trades, "
                  f"{yes_wins}W/{len(yes_trades)-yes_wins}L "
                  f"({yes_wins/len(yes_trades):.0%}), "
                  f"P&L=${yes_pnl:+.2f}")
        else:
            print(f"  YES: 0 trades")
        if no_trades:
            no_pnl = sum(r["simulated_pnl"] for r in no_trades)
            no_wins_count = sum(1 for r in no_trades if r["simulated_pnl"] > 0)
            print(f"  NO:  {len(no_trades)} trades, "
                  f"{no_wins_count}W/{len(no_trades)-no_wins_count}L "
                  f"({no_wins_count/len(no_trades):.0%}), "
                  f"P&L=${no_pnl:+.2f}")
        else:
            print(f"  NO:  0 trades")

        # --- Win rate by edge bucket ---
        edge_buckets: dict[str, dict] = {}
        bucket_order = ["<0.15", "0.15-0.25", "0.25-0.35", "0.35-0.50", "0.50+"]
        for r in pnl_records:
            edge = abs(r.get("edge", 0))
            if edge < 0.15:
                bucket = "<0.15"
            elif edge < 0.25:
                bucket = "0.15-0.25"
            elif edge < 0.35:
                bucket = "0.25-0.35"
            elif edge < 0.50:
                bucket = "0.35-0.50"
            else:
                bucket = "0.50+"

            if bucket not in edge_buckets:
                edge_buckets[bucket] = {"wins": 0, "total": 0, "pnl": 0.0}
            edge_buckets[bucket]["total"] += 1
            edge_buckets[bucket]["pnl"] += r["simulated_pnl"]
            if r["simulated_pnl"] > 0:
                edge_buckets[bucket]["wins"] += 1

        print(f"\n  --- Win Rate by Edge Bucket ---")
        print(f"  {'Bucket':<12s} {'Trades':>7s} {'WinRate':>8s} {'P&L':>10s}")
        for bucket in bucket_order:
            if bucket in edge_buckets:
                eb = edge_buckets[bucket]
                wr = eb["wins"] / eb["total"] if eb["total"] > 0 else 0
                print(f"  {bucket:<12s} {eb['total']:>7d} {wr:>7.0%} ${eb['pnl']:>+9.2f}")

    # --- Calibration ---
    if len(model_brier_scores) >= 10:
        print(f"\n  --- Model Calibration (predicted P(YES) vs actual YES rate) ---")
        bins: dict[int, list[float]] = {}
        for r in resolved:
            if r.get("model_prob_yes") is None:
                continue
            actual_yes = 1.0 if r["resolution"] == "Yes" else 0.0
            p = r["model_prob_yes"]
            bin_idx = min(9, int(p * 10))
            bins.setdefault(bin_idx, []).append(actual_yes)

        print(f"  {'Bin':>8s} {'Predicted':>10s} {'Actual':>8s} {'N':>5s}")
        for b in range(10):
            if b in bins and bins[b]:
                actual_freq = sum(bins[b]) / len(bins[b])
                count = len(bins[b])
                print(f"  {b*10:>3d}-{b*10+10:<3d}% {b*10+5:>8d}%  {actual_freq:>7.0%} {count:>5d}")

    # --- Market calibration ---
    if len(market_brier_scores) >= 10:
        print(f"\n  --- Market Calibration (market YES price vs actual YES rate) ---")
        mkt_bins: dict[int, list[float]] = {}
        for r in resolved:
            if r.get("yes_price") is None:
                continue
            actual_yes = 1.0 if r["resolution"] == "Yes" else 0.0
            p = r["yes_price"]
            if p <= 0.01 or p >= 0.99:
                continue  # skip degenerate prices
            bin_idx = min(9, int(p * 10))
            mkt_bins.setdefault(bin_idx, []).append(actual_yes)

        print(f"  {'Bin':>8s} {'MktPrice':>10s} {'Actual':>8s} {'N':>5s}")
        for b in range(10):
            if b in mkt_bins and mkt_bins[b]:
                actual_freq = sum(mkt_bins[b]) / len(mkt_bins[b])
                count = len(mkt_bins[b])
                print(f"  {b*10:>3d}-{b*10+10:<3d}% {b*10+5:>8d}%  {actual_freq:>7.0%} {count:>5d}")

    # --- Mispricing Analysis (per price bracket) ---
    if resolved:
        print(f"\n  --- Mispricing Analysis (YES price bracket -> actual YES rate) ---")
        print(f"  {'Bracket':>10s}  {'n':>5s}  {'YES%':>6s}  {'Exp':>6s}  {'Edge':>6s}  {'YesPnL':>8s}  {'NoPnL':>8s}")
        print(f"  {'-'*58}")

        brackets = [
            (0.0, 0.10), (0.10, 0.20), (0.20, 0.30), (0.30, 0.40), (0.40, 0.50),
            (0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 1.01),
        ]

        for lo, hi in brackets:
            bracket_recs = [r for r in resolved
                           if r.get("yes_price") is not None
                           and lo <= r["yes_price"] < hi]
            if not bracket_recs:
                continue
            n = len(bracket_recs)
            yes_rate = sum(1 for r in bracket_recs if r["resolution"] == "Yes") / n
            expected = (lo + hi) / 2
            edge = yes_rate - expected
            label = f"{int(lo*100)}-{int(hi*100)}%"

            # P&L if you always bought YES/NO in this bracket ($1 bets)
            yes_pnl_b = 0.0
            no_pnl_b = 0.0
            for r in bracket_recs:
                yp = r["yes_price"]
                np_ = r["no_price"]
                fee = TAKER_FEE
                if r["resolution"] == "Yes":
                    yes_pnl_b += (1.0 / yp) * (1.0 - yp) - fee if yp > 0 else -fee
                    no_pnl_b += -1.0 - fee
                else:
                    yes_pnl_b += -1.0 - fee
                    no_pnl_b += (1.0 / np_) * (1.0 - np_) - fee if np_ > 0 else -fee

            print(f"  {label:>10s}  {n:>5d}  {yes_rate:>5.0%}  {expected:>5.0%}  {edge:>+5.0%}  "
                  f"${yes_pnl_b:>+7.2f}  ${no_pnl_b:>+7.2f}")

    print(f"\n{'='*70}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bulk historical backtest against resolved Polymarket weather markets",
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default="2026-02-03",
        help="Start date (YYYY-MM-DD), default: 2026-02-03",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default="2026-04-19",
        help="End date (YYYY-MM-DD), default: 2026-04-19",
    )
    parser.add_argument(
        "--cities",
        type=str,
        default=None,
        help="Comma-separated city names (default: all cities)",
    )
    parser.add_argument(
        "--score-only",
        action="store_true",
        help="Only print summary report from existing data (no API calls)",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.score_only:
        print_summary_report()
        return

    try:
        start = date.fromisoformat(args.start_date)
        end = date.fromisoformat(args.end_date)
    except ValueError as exc:
        print(f"Invalid date format: {exc}", file=sys.stderr)
        sys.exit(1)

    if start > end:
        print("start-date must be before end-date", file=sys.stderr)
        sys.exit(1)

    cities: list[str] | None = None
    if args.cities:
        cities = [c.strip() for c in args.cities.split(",")]

    run_historical_backtest(start, end, cities)


if __name__ == "__main__":
    main()
