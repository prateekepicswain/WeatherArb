"""Orderbook depth evaluation for Polymarket weather contracts.

Queries the Polymarket CLOB API to get raw orderbook data and calculates
how much we can safely trade without excessive slippage.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

CLOB_BOOK_URL = "https://clob.polymarket.com/book"

# In-memory cache: token_id -> (timestamp, orderbook_dict)
_book_cache: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 30  # seconds


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class DepthInfo:
    """Summary of available liquidity on one side of an orderbook."""

    total_shares: float      # total shares available across all levels
    total_usd: float         # total USD value (sum of shares * price per level)
    levels: int              # number of orderbook levels
    weighted_avg_price: float  # volume-weighted average price
    best_price: float        # best bid or ask


# ---------------------------------------------------------------------------
# API interaction
# ---------------------------------------------------------------------------


def fetch_orderbook(token_id: str) -> dict:
    """Fetch the raw orderbook for a token from the Polymarket CLOB API.

    Returns:
        dict with keys 'bids' and 'asks', each a list of
        {"price": str, "size": str} dicts.

    Raises:
        RuntimeError: If the API request fails or the response is malformed.
    """
    # Check cache first
    now = time.monotonic()
    if token_id in _book_cache:
        cached_time, cached_result = _book_cache[token_id]
        if now - cached_time < _CACHE_TTL:
            return cached_result

    try:
        resp = httpx.get(
            CLOB_BOOK_URL,
            params={"token_id": token_id},
            timeout=5.0,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Polymarket CLOB request failed: {exc}") from exc

    if resp.status_code != 200:
        raise RuntimeError(
            f"Polymarket CLOB returned {resp.status_code}: {resp.text[:200]}"
        )

    data = resp.json()

    if "bids" not in data or "asks" not in data:
        raise RuntimeError(
            f"Polymarket CLOB response missing 'bids'/'asks': {resp.text[:200]}"
        )

    _book_cache[token_id] = (now, data)
    return data


# ---------------------------------------------------------------------------
# Depth calculation
# ---------------------------------------------------------------------------


def _parse_levels(raw_levels: list[dict]) -> list[tuple[float, float]]:
    """Parse raw orderbook levels into (price, size) float tuples, sorted ascending.

    The CLOB API does NOT guarantee sort order. We always sort ascending
    (cheapest first) so that buying walks from best to worst price.
    """
    parsed: list[tuple[float, float]] = []
    for level in raw_levels:
        price = float(level["price"])
        size = float(level["size"])
        if price > 0 and size > 0:
            parsed.append((price, size))
    parsed.sort(key=lambda x: x[0])
    return parsed


def _empty_depth_info() -> DepthInfo:
    """Return a zero-depth DepthInfo for empty orderbooks."""
    return DepthInfo(
        total_shares=0.0,
        total_usd=0.0,
        levels=0,
        weighted_avg_price=0.0,
        best_price=0.0,
    )


def calculate_depth(
    orderbook: dict,
    side: str,
    price_limit: float | None = None,
) -> DepthInfo:
    """Calculate available liquidity on one side of the orderbook.

    Args:
        orderbook: Raw orderbook dict from fetch_orderbook.
        side: "buy_yes" or "buy_no" — determines whether we walk asks or bids.
              For buying we consume asks (ascending price).
        price_limit: If set, only include levels at or below this price (for
                     asks) or at or above this price (for bids).

    Returns:
        DepthInfo summarising the available liquidity.
    """
    if side not in ("buy_yes", "buy_no"):
        raise ValueError(f"side must be 'buy_yes' or 'buy_no', got {side!r}")

    # For buying: we consume asks (sorted lowest-first by the API)
    raw_levels = orderbook.get("asks", [])
    levels = _parse_levels(raw_levels)

    if not levels:
        return _empty_depth_info()

    # Asks are sorted lowest first — filter by price_limit
    if price_limit is not None:
        levels = [(p, s) for p, s in levels if p <= price_limit]

    if not levels:
        return _empty_depth_info()

    total_shares = 0.0
    total_usd = 0.0
    for price, size in levels:
        total_shares += size
        total_usd += size * price

    weighted_avg_price = total_usd / total_shares if total_shares > 0 else 0.0
    best_price = levels[0][0]  # lowest ask = best for buyer

    return DepthInfo(
        total_shares=round(total_shares, 4),
        total_usd=round(total_usd, 4),
        levels=len(levels),
        weighted_avg_price=round(weighted_avg_price, 6),
        best_price=best_price,
    )


# ---------------------------------------------------------------------------
# Fill simulation
# ---------------------------------------------------------------------------


def effective_fill_price(
    orderbook: dict,
    side: str,
    amount_usd: float,
) -> float | None:
    """Simulate filling an order and return the volume-weighted average price.

    Walks the asks (for buying), accumulating shares at each price level
    until the USD budget is exhausted.

    Args:
        orderbook: Raw orderbook dict from fetch_orderbook.
        side: "buy_yes" or "buy_no".
        amount_usd: Total USD to spend.

    Returns:
        Weighted average fill price (total_spent / total_shares), or None
        if the book cannot fully fill the requested amount.
    """
    if side not in ("buy_yes", "buy_no"):
        raise ValueError(f"side must be 'buy_yes' or 'buy_no', got {side!r}")

    raw_levels = orderbook.get("asks", [])
    levels = _parse_levels(raw_levels)

    if not levels or amount_usd <= 0:
        return None

    remaining_usd = amount_usd
    total_shares = 0.0
    total_spent = 0.0

    for price, size in levels:
        if remaining_usd <= 0:
            break

        # How many shares can we buy at this level with remaining budget?
        max_shares_by_budget = remaining_usd / price
        shares_at_level = min(max_shares_by_budget, size)

        cost = shares_at_level * price
        total_shares += shares_at_level
        total_spent += cost
        remaining_usd -= cost

    if remaining_usd > 0.01:
        # Book couldn't fill the full amount (allowing for float rounding)
        return None

    if total_shares == 0:
        return None

    return round(total_spent / total_shares, 6)


# ---------------------------------------------------------------------------
# Position sizing
# ---------------------------------------------------------------------------


def max_safe_bet(
    orderbook: dict,
    side: str,
    price_limit: float,
    vol_constraint_factor: float = 0.75,
) -> float:
    """Calculate the maximum USD we should bet given book depth.

    Sums all USD available at ask levels <= price_limit, then scales down
    by vol_constraint_factor to avoid taking too much of the book.

    Args:
        orderbook: Raw orderbook dict from fetch_orderbook.
        side: "buy_yes" or "buy_no".
        price_limit: Only consider ask levels at or below this price.
        vol_constraint_factor: Fraction of available liquidity we're willing
                               to take (default 0.75 = 75%).

    Returns:
        Maximum safe bet in USD. Enforces a $1 minimum (Polymarket minimum
        notional) — returns 0.0 if even $1 isn't available.
    """
    if side not in ("buy_yes", "buy_no"):
        raise ValueError(f"side must be 'buy_yes' or 'buy_no', got {side!r}")

    depth = calculate_depth(orderbook, side, price_limit=price_limit)

    raw_max = depth.total_usd * vol_constraint_factor

    # Enforce Polymarket $1 minimum notional
    if raw_max < 1.0:
        return 0.0

    return round(raw_max, 2)


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------


def get_depth_summary(
    token_id: str,
    side: str,
    amount_usd: float,
    price_limit: float,
) -> dict:
    """Fetch the orderbook and compute a full depth summary.

    Convenience function that ties together all depth calculations.

    Args:
        token_id: Polymarket CLOB token ID.
        side: "buy_yes" or "buy_no".
        amount_usd: Desired bet size in USD.
        price_limit: Maximum acceptable price.

    Returns:
        dict with keys:
            depth_info    — DepthInfo for the relevant side
            effective_price — weighted avg fill price, or None if unfillable
            max_safe      — max USD we should safely bet
            slippage      — effective_price - best_price (or None)
    """
    book = fetch_orderbook(token_id)
    depth_info = calculate_depth(book, side, price_limit=price_limit)
    eff_price = effective_fill_price(book, side, amount_usd)
    safe = max_safe_bet(book, side, price_limit)

    slippage: float | None = None
    if eff_price is not None and depth_info.best_price > 0:
        slippage = round(eff_price - depth_info.best_price, 6)

    return {
        "depth_info": depth_info,
        "effective_price": eff_price,
        "max_safe": safe,
        "slippage": slippage,
    }
