"""Strategy engine for WeatherArb.

Takes weather contracts and NOAA exceedance probabilities, identifies
mispricings, sizes positions via fractional Kelly, and ranks signals.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from simmer_sdk.sizing import expected_value, size_position

from config import CITY_ICAO, CITY_TIERS, Config, EXACT_PROB_FLOOR
from depth import effective_fill_price, fetch_orderbook, max_safe_bet, calculate_depth
from scanner import WeatherContract

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class Signal:
    """A trading signal produced by evaluating a contract against NOAA data."""

    contract: WeatherContract
    noaa_prob: float        # NOAA-estimated probability the event occurs
    market_price: float     # market YES price for the chosen side
    edge: float             # noaa_prob - market_price (for YES); symmetric for NO
    side: str               # "yes" or "no"
    ev: float               # expected value per dollar risked
    suggested_amount: float # Kelly-sized position in dollars
    city_tier: str          # "A", "B", or "C"
    confidence: str         # "high", "medium", or "low"
    ensemble_std: float | None = None      # ensemble standard deviation (°F)
    model_prob_adj: float | None = None    # model_prob after EXACT_PROB_FLOOR (None if unchanged)
    # Depth-aware fields (populated after orderbook analysis)
    max_fillable: float | None = None       # max USD fillable from book depth
    effective_price: float | None = None    # VWAP fill price for suggested_amount
    slippage: float | None = None           # effective_price - best_price
    depth_available: float | None = None    # total USD on our side of book


# ---------------------------------------------------------------------------
# Confidence classification
# ---------------------------------------------------------------------------

_CONFIDENCE_ORDER = {"high": 0, "medium": 1, "low": 2}


def _classify_confidence(
    edge: float,
    city_tier: str,
    ensemble_std: float | None = None,
) -> str:
    """Assign confidence based on edge magnitude, tier, and ensemble agreement."""
    if ensemble_std is not None and ensemble_std > 5.0:
        return "low"  # too uncertain regardless of edge
    if edge >= 0.25 and city_tier in ("A", "B"):
        return "high"
    if edge >= 0.15:
        return "medium"
    return "low"


# ---------------------------------------------------------------------------
# Core evaluation
# ---------------------------------------------------------------------------


def evaluate_contract(
    contract: WeatherContract,
    noaa_prob: float,
    config: Config,
    ensemble_std: float | None = None,
) -> Signal | None:
    """Evaluate a single contract against the NOAA probability estimate.

    Returns a Signal when a tradeable edge exists, or None otherwise.
    """
    # ---- Forecast horizon gate ----
    try:
        contract_date = date.fromisoformat(contract.date)
    except ValueError:
        return None

    days_out = (contract_date - date.today()).days
    if days_out < 0 or days_out > config.max_forecast_days:
        return None

    # ---- Block international exact bins (58% resolution mismatch) ----
    if config.block_intl_exact and contract.market_type == "exact":
        icao = CITY_ICAO.get(contract.city)
        if icao is None or not icao.startswith("K"):
            return None

    # ---- Edge calculation for both sides ----
    # For exact bins: floor model_prob at EXACT_PROB_FLOOR to correct for systematic
    # overconfidence (model assigns 2-10% but actual hit rate is ~30%).
    model_prob_for_edge = noaa_prob
    if contract.market_type == "exact":
        model_prob_for_edge = max(noaa_prob, EXACT_PROB_FLOOR)
    yes_edge = model_prob_for_edge - contract.yes_price
    no_edge = (1.0 - model_prob_for_edge) - contract.no_price

    # ---- Side selection ----
    if config.block_yes_side:
        # v4: block YES entirely — 2W/11L all-time, model edge is NO-side only
        side = "no"
        edge = no_edge
        p_win = 1.0 - model_prob_for_edge
        market_price = contract.no_price
    elif yes_edge >= no_edge:
        side = "yes"
        edge = yes_edge
        p_win = model_prob_for_edge
        market_price = contract.yes_price
    else:
        side = "no"
        edge = no_edge
        p_win = 1.0 - model_prob_for_edge
        market_price = contract.no_price

    # ---- Minimum price filter (skip extreme prices) ----
    if market_price < config.min_market_price:
        return None

    # ---- Minimum edge filter ----
    if edge < config.min_edge:
        return None

    # ---- EV and position sizing ----
    ev = expected_value(p_win, market_price)

    if config.use_flat_sizing:
        suggested_amount = config.flat_size_usd
    else:
        suggested_amount = size_position(
            p_win=p_win,
            market_price=market_price,
            bankroll=config.bankroll,
            method="fractional_kelly",
            kelly_multiplier=config.kelly_multiplier,
            min_ev=0.0,
        )

    # Cap at max allowable fraction of bankroll
    max_amount = config.max_position_fraction * config.bankroll
    suggested_amount = min(suggested_amount, max_amount)

    # ---- Notional exposure cap ----
    # Cap max payout so penny-priced contracts don't create outsized exposure.
    # E.g., $10 at $0.03 = 333 shares = $333 payout. Cap payout at 5x max position.
    MAX_PAYOUT_RATIO = 5.0
    if market_price > 0:
        max_payout = MAX_PAYOUT_RATIO * max_amount
        max_cost_for_payout = max_payout * market_price
        if suggested_amount > max_cost_for_payout:
            suggested_amount = round(max_cost_for_payout, 2)

    # Don't emit a signal for zero-size positions
    if suggested_amount <= 0:
        return None

    # ---- Reduce size for high-edge exact bins (calibration overconfidence) ----
    # High computed edge on exact bins is most likely inflated (τ = -0.146).
    # Cap to $10 instead of flat $15 to reduce capital on worst-calibrated signals.
    if contract.market_type == "exact" and edge > 0.25:
        suggested_amount = min(suggested_amount, 10.0)

    # ---- Confidence ----
    city_tier = CITY_TIERS.get(contract.city, "C")
    confidence = _classify_confidence(edge, city_tier, ensemble_std)

    model_prob_adj = round(model_prob_for_edge, 4) if model_prob_for_edge != noaa_prob else None

    return Signal(
        contract=contract,
        noaa_prob=noaa_prob,
        market_price=market_price,
        edge=round(edge, 4),
        side=side,
        ev=round(ev, 4),
        suggested_amount=round(suggested_amount, 2),
        city_tier=city_tier,
        confidence=confidence,
        ensemble_std=round(ensemble_std, 2) if ensemble_std is not None else None,
        model_prob_adj=model_prob_adj,
    )


logger = logging.getLogger(__name__)

# Maximum slippage as a fraction of edge before we reject the signal.
_MAX_SLIPPAGE_EDGE_RATIO = 0.50


def apply_depth_constraints(signal: Signal) -> Signal | None:
    """Enrich a signal with orderbook depth data and cap position size.

    Fetches the orderbook for the signal's contract (requires a token ID),
    calculates max safe bet, effective fill price, and slippage.  Caps
    ``suggested_amount`` at the orderbook-determined max.  Returns None
    if the signal is un-tradeable (no token ID, insufficient depth, or
    slippage eats more than 50 % of edge).
    """
    contract = signal.contract
    token_id = contract.yes_token_id if signal.side == "yes" else contract.no_token_id

    if not token_id:
        logger.debug("No token ID for %s side=%s — skipping depth check", contract.market_id, signal.side)
        return signal  # pass through un-enriched; we can still paper-trade via simmer

    book_side = "buy_yes" if signal.side == "yes" else "buy_no"

    try:
        book = fetch_orderbook(token_id)
    except RuntimeError as exc:
        logger.warning("Orderbook fetch failed for %s: %s", token_id[:20], exc)
        return signal

    # Total book depth
    depth_info = calculate_depth(book, book_side, price_limit=signal.market_price + 0.10)
    signal.depth_available = round(depth_info.total_usd, 2)

    # Max safe bet (75% of available liquidity below our price limit)
    safe = max_safe_bet(book, book_side, price_limit=signal.market_price + 0.05)
    signal.max_fillable = safe

    if safe <= 0:
        logger.info("No fillable depth for %s %s — dropping signal", contract.city, contract.market_id[:12])
        return None

    # Cap suggested amount at book depth
    original_amount = signal.suggested_amount
    signal.suggested_amount = min(signal.suggested_amount, safe)

    # Effective fill price for the (possibly capped) amount
    eff = effective_fill_price(book, book_side, signal.suggested_amount)
    signal.effective_price = eff

    if eff is not None and depth_info.best_price > 0:
        signal.slippage = round(eff - depth_info.best_price, 6)

        # Slippage guard: reject if slippage eats too much of the edge
        if signal.edge > 0 and signal.slippage / signal.edge > _MAX_SLIPPAGE_EDGE_RATIO:
            logger.info(
                "Slippage %.4f eats %.0f%% of edge %.4f for %s — dropping",
                signal.slippage, 100 * signal.slippage / signal.edge,
                signal.edge, contract.city,
            )
            return None

    if signal.suggested_amount < original_amount:
        logger.info(
            "Capped %s from $%.2f to $%.2f (book depth $%.2f)",
            contract.city, original_amount, signal.suggested_amount, safe,
        )

    return signal


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def rank_signals(signals: list[Signal]) -> list[Signal]:
    """Sort signals by confidence then edge, dropping low-confidence entries."""
    filtered = [s for s in signals if s.confidence != "low"]
    filtered.sort(key=lambda s: (_CONFIDENCE_ORDER[s.confidence], -s.edge))
    return filtered


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


def format_signal_table(signals: list[Signal]) -> str:
    """Return a human-readable table of trading signals."""
    if not signals:
        return "No signals."

    # Check if any signals have depth data
    has_depth = any(s.depth_available is not None for s in signals)

    headers = [
        "City",
        "Date",
        "Threshold",
        "Side",
        "Mkt",
        "NOAA",
        "Edge",
        "Amount",
        "Conf",
    ]
    if has_depth:
        headers += ["Depth", "Slip", "AdjEdge"]

    rows: list[list[str]] = []
    for s in signals:
        row = [
            s.contract.city,
            s.contract.date,
            f"{s.contract.threshold_f:.0f}F",
            s.side.upper(),
            f"{s.market_price:.2f}",
            f"{s.noaa_prob:.2f}",
            f"{s.edge:+.2f}",
            f"${s.suggested_amount:.2f}",
            s.confidence[:3],
        ]
        if has_depth:
            depth_str = f"${s.depth_available:.0f}" if s.depth_available is not None else "—"
            slip_str = f"{s.slippage:+.3f}" if s.slippage is not None else "—"
            adj_edge = s.edge - (s.slippage or 0)
            adj_str = f"{adj_edge:+.2f}" if s.slippage is not None else f"{s.edge:+.2f}"
            row += [depth_str, slip_str, adj_str]
        rows.append(row)

    # Compute column widths
    col_widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            col_widths[i] = max(col_widths[i], len(cell))

    def _fmt_row(cells: list[str]) -> str:
        return "  ".join(cell.ljust(col_widths[i]) for i, cell in enumerate(cells))

    lines = [_fmt_row(headers), "-" * sum(col_widths) + "-" * (2 * (len(headers) - 1))]
    for row in rows:
        lines.append(_fmt_row(row))

    return "\n".join(lines)
