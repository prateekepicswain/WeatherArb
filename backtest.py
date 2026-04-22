"""Forward backtesting pipeline for WeatherArb.

Logs predictions and paper trades to JSONL files, resolves actual
temperatures via Open-Meteo Archive API, computes Brier scores and
calibration metrics.

Usage (via main.py):
    python main.py --backtest --clob   # full cycle: scan + log + resolve + score
    python main.py --resolve           # resolve outcomes only
    python main.py --score             # score existing logs only
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

from config import CITY_COORDS, CITY_ICAO, CITY_TIMEZONE, MODEL_VERSION
from noaa import fetch_metar_daily_high

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

STATE_DIR = Path(__file__).parent / "state"
FORECAST_SNAPSHOTS = STATE_DIR / "forecast_snapshots.jsonl"
PREDICTIONS = STATE_DIR / "predictions.jsonl"
PAPER_TRADES = STATE_DIR / "paper_trades.jsonl"
OUTCOMES = STATE_DIR / "outcomes.jsonl"

ARCHIVE_API = "https://archive-api.open-meteo.com/v1/archive"
CLOB_MARKET_URL = "https://clob.polymarket.com/markets"


# ---------------------------------------------------------------------------
# JSONL primitives
# ---------------------------------------------------------------------------


def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(exist_ok=True)


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_jsonl(path: Path, record: dict) -> None:
    """Append one JSON record as a single line."""
    _ensure_state_dir()
    with open(path, "a") as f:
        f.write(json.dumps(record) + "\n")


def _load_jsonl(path: Path) -> list[dict]:
    """Load all records from a JSONL file."""
    if not path.exists():
        return []
    records: list[dict] = []
    for line in path.read_text().strip().split("\n"):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("Skipping corrupt JSONL line in %s: %s", path.name, line[:80])
    return records


# ---------------------------------------------------------------------------
# Logging functions (called during scan)
# ---------------------------------------------------------------------------


def log_forecast_snapshot(
    city: str,
    target_date: str,
    ensemble_mean: float,
    ensemble_std: float,
    member_count: int,
    source: str = "ensemble",
) -> None:
    """Log the forecast state for a city/date pair.

    Args:
        source: "ensemble" for Open-Meteo ensemble, "mos" for IEM MOS.
    """
    _append_jsonl(FORECAST_SNAPSHOTS, {
        "ts": _ts(),
        "city": city,
        "target_date": target_date,
        "ensemble_mean": round(ensemble_mean, 1),
        "ensemble_std": round(ensemble_std, 1),
        "member_count": member_count,
        "unit": "fahrenheit",
        "source": source,
    })


def log_prediction(
    city: str,
    target_date: str,
    market_type: str,
    threshold_f: float,
    threshold_hi_f: float,
    model_prob: float,
    market_price: float,
    edge: float,
    side: str,
    market_id: str,
) -> None:
    """Log a model prediction (one per contract, regardless of whether we trade)."""
    _append_jsonl(PREDICTIONS, {
        "ts": _ts(),
        "city": city,
        "target_date": target_date,
        "market_type": market_type,
        "threshold_f": threshold_f,
        "threshold_hi_f": threshold_hi_f,
        "model_prob": round(model_prob, 4),
        "market_price": round(market_price, 4),
        "edge": round(edge, 4),
        "side": side,
        "market_id": market_id,
    })


def log_paper_trade(signal) -> None:
    """Log a paper trade from a strategy Signal object."""
    c = signal.contract
    _append_jsonl(PAPER_TRADES, {
        "ts": _ts(),
        "city": c.city,
        "target_date": c.date,
        "market_type": c.market_type,
        "threshold_f": c.threshold_f,
        "threshold_hi_f": c.threshold_hi_f,
        "model_prob": round(signal.noaa_prob, 4),
        "model_prob_adj": round(signal.model_prob_adj, 4) if signal.model_prob_adj is not None else None,
        "market_price": round(signal.market_price, 4),
        "edge": round(signal.edge, 4),
        "side": signal.side,
        "position_usd": round(signal.suggested_amount, 2),
        "effective_price": round(signal.effective_price, 4) if signal.effective_price is not None else signal.market_price,
        "slippage": round(signal.slippage, 4) if signal.slippage is not None else 0.0,
        "depth_available": round(signal.depth_available, 2) if signal.depth_available is not None else None,
        "confidence": signal.confidence,
        "market_id": c.market_id,
        "model_version": MODEL_VERSION,
    })


# ---------------------------------------------------------------------------
# Outcome resolution
# ---------------------------------------------------------------------------


def fetch_actual_temperature(
    city: str,
    target_date: date,
    timeout: float = 10.0,
) -> tuple[float | None, str]:
    """Fetch observed daily max, preferring IEM METAR over Open-Meteo Archive.

    METAR provides airport station data — the same underlying source as
    Weather Underground (Polymarket's resolution oracle). Falls back to
    Open-Meteo Archive (grid-interpolated) if METAR is unavailable.

    Returns (temperature_f, source) where source is "metar" or "open-meteo".
    """
    # Try METAR first (station-aligned with Weather Underground)
    icao = CITY_ICAO.get(city)
    tz_name = CITY_TIMEZONE.get(city)
    if icao and tz_name:
        metar_temp = fetch_metar_daily_high(icao, target_date, tz_name, timeout=timeout)
        if metar_temp is not None:
            return metar_temp, "metar"

    # Fall back to Open-Meteo Archive (grid-interpolated)
    coords = CITY_COORDS.get(city)
    if not coords:
        return None, "none"

    lat, lon = coords

    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": target_date.isoformat(),
        "end_date": target_date.isoformat(),
        "daily": "temperature_2m_max",
        "temperature_unit": "fahrenheit",
    }

    try:
        resp = httpx.get(ARCHIVE_API, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.debug("Archive API failed for %s %s: %s", city, target_date, exc)
        return None, "none"

    daily = data.get("daily", {})
    temps = daily.get("temperature_2m_max", [])
    if temps and temps[0] is not None:
        return float(temps[0]), "open-meteo"
    return None, "none"


def _check_outcome(
    actual_f: float,
    market_type: str,
    threshold_f: float,
    threshold_hi_f: float,
    side: str,
) -> bool:
    """Determine if a prediction/trade won given the actual temperature.

    For exceedance: YES wins if actual >= threshold
    For range/exact: YES wins if threshold <= actual < threshold_hi
    Then flip for NO side.
    """
    if market_type == "exceedance":
        yes_won = actual_f >= threshold_f
    elif market_type in ("range", "exact"):
        yes_won = threshold_f <= actual_f < threshold_hi_f
    else:
        return False

    return yes_won if side == "yes" else not yes_won


def fetch_polymarket_resolution(condition_id: str) -> dict | None:
    """Query Polymarket CLOB API for a market's resolution status.

    Returns dict with 'resolved', 'winner' ('Yes'/'No'), 'closed', or None on error.
    This is the ground truth — Polymarket resolves using Weather Underground
    airport station data, not Open-Meteo grid data.
    """
    try:
        resp = httpx.get(
            f"{CLOB_MARKET_URL}/{condition_id}",
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.debug("Polymarket resolution query failed for %s: %s", condition_id[:20], exc)
        return None

    closed = data.get("closed", False)
    tokens = data.get("tokens", [])
    winning_token = next((t for t in tokens if t.get("winner")), None)

    return {
        "resolved": closed and winning_token is not None,
        "closed": closed,
        "winner": winning_token["outcome"] if winning_token else None,
    }


def resolve_outcomes(days_back: int = 5) -> int:
    """Resolve trade outcomes by querying Polymarket for actual market resolutions.

    For each unresolved market_id in paper_trades.jsonl, queries the Polymarket
    CLOB API to check if the market has resolved and who won (YES or NO).
    This is the authoritative source — Polymarket resolves using Weather
    Underground airport station data.

    Falls back to Open-Meteo Archive for forecast bias tracking (separate
    from win/loss determination).

    Returns count of new resolutions.
    """
    trades = _load_jsonl(PAPER_TRADES)
    predictions = _load_jsonl(PREDICTIONS)
    if not trades and not predictions:
        logger.info("No trades or predictions to resolve.")
        return 0

    # Collect all unique market_ids from trades and predictions
    all_records = trades + predictions
    market_ids: dict[str, dict] = {}  # market_id -> first record with that id
    for rec in all_records:
        mid = rec.get("market_id", "")
        if mid and mid not in market_ids:
            market_ids[mid] = rec

    # Already resolved
    existing_outcomes = _load_jsonl(OUTCOMES)
    resolved_market_ids: set[str] = {rec["market_id"] for rec in existing_outcomes if "market_id" in rec}

    today = date.today()
    resolved = 0

    for market_id, rec in sorted(market_ids.items(), key=lambda x: (x[1].get("target_date", ""), x[1].get("city", ""))):
        if market_id in resolved_market_ids:
            continue

        target_date_str = rec.get("target_date", "")
        try:
            target = date.fromisoformat(target_date_str)
        except ValueError:
            continue

        # Only try to resolve dates that have passed
        if target >= today:
            continue

        # Query Polymarket for the actual resolution
        result = fetch_polymarket_resolution(market_id)
        if result is None or not result["resolved"]:
            continue

        city = rec.get("city", "")
        winner = result["winner"]  # "Yes" or "No"

        # Fetch actual temp from METAR (preferred) or Open-Meteo Archive for bias tracking
        actual_temp, temp_source = fetch_actual_temperature(city, target) if city in CITY_COORDS else (None, "none")

        _append_jsonl(OUTCOMES, {
            "ts": _ts(),
            "city": city,
            "target_date": target_date_str,
            "market_id": market_id,
            "winner": winner,
            "source": "polymarket",
            "actual_high_f": round(actual_temp, 1) if actual_temp is not None else None,
            "temp_source": temp_source,
        })

        temp_str = f" (actual={actual_temp:.1f}F via {temp_source})" if actual_temp else ""
        print(f"  RESOLVED: {city} {target_date_str} {market_id[:16]}... -> {winner} won{temp_str}")
        resolved += 1

    return resolved


def refresh_outcome_temps() -> int:
    """Re-fetch actual_high_f for all existing outcomes using METAR.

    Rewrites outcomes.jsonl with METAR-sourced temperatures, preserving
    all other fields (winner, market_id, etc.). This fixes the resolution
    mismatch from the old Open-Meteo grid-interpolated temperatures.
    """
    outcomes = _load_jsonl(OUTCOMES)
    if not outcomes:
        return 0

    updated = 0
    for rec in outcomes:
        city = rec.get("city", "")
        target_date_str = rec.get("target_date", "")
        if not city or not target_date_str:
            continue

        try:
            target = date.fromisoformat(target_date_str)
        except ValueError:
            continue

        actual_temp, temp_source = fetch_actual_temperature(city, target)
        if actual_temp is not None:
            old_temp = rec.get("actual_high_f")
            rec["actual_high_f"] = round(actual_temp, 1)
            rec["temp_source"] = temp_source
            if old_temp is not None and abs(actual_temp - old_temp) > 0.5:
                logger.info(
                    "  %s %s: %.1f -> %.1f (%s, delta %+.1fF)",
                    city, target_date_str, old_temp, actual_temp,
                    temp_source, actual_temp - old_temp,
                )
                updated += 1

    # Rewrite the file
    import json as _json
    OUTCOMES.write_text(
        "\n".join(_json.dumps(rec) for rec in outcomes) + "\n"
    )
    return updated


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


TAKER_FEE = 0.02  # Polymarket taker fee (2%)


def _check_trade_won(trade: dict, outcomes_by_market: dict[str, dict]) -> bool | None:
    """Check if a trade won using Polymarket's actual resolution.

    Returns True (won), False (lost), or None (not yet resolved).
    """
    market_id = trade.get("market_id", "")
    outcome = outcomes_by_market.get(market_id)
    if not outcome or "winner" not in outcome:
        return None

    winner = outcome["winner"]  # "Yes" or "No"
    our_side = trade["side"].capitalize()  # "Yes" or "No"
    return our_side == winner


def score_predictions() -> dict | None:
    """Score paper trades and predictions against Polymarket's actual resolutions.

    Uses the authoritative Polymarket resolution (YES won or NO won) rather
    than re-deriving outcomes from temperature data. This ensures our P&L
    matches what would actually happen on Polymarket.

    Returns a metrics dict, or None if insufficient data.
    Prints a formatted report to stdout.
    """
    outcomes = _load_jsonl(OUTCOMES)

    # Index outcomes by market_id (new format) and by (city, date) for backwards compat
    outcomes_by_market: dict[str, dict] = {}
    outcomes_by_key: dict[tuple[str, str], dict] = {}
    for rec in outcomes:
        if "market_id" in rec:
            outcomes_by_market[rec["market_id"]] = rec
        outcomes_by_key[(rec["city"], rec["target_date"])] = rec

    trades = _load_jsonl(PAPER_TRADES)
    predictions = _load_jsonl(PREDICTIONS)
    snapshots = _load_jsonl(FORECAST_SNAPSHOTS)

    if not outcomes_by_market and not outcomes_by_key:
        print("\n  No outcomes resolved yet. Run again after target dates have passed.")
        return None

    # --- Score paper trades ---
    wins = 0
    losses = 0
    total_pnl = 0.0
    brier_scores: list[float] = []
    trade_pnls: list[float] = []
    poly_trade_count = 0
    inferred_trade_count = 0
    # Per-category tracking
    cat_stats: dict[str, dict] = {}

    def _update_cat(cat_key: str, won: bool, pnl: float) -> None:
        if cat_key not in cat_stats:
            cat_stats[cat_key] = {"wins": 0, "losses": 0, "pnl": 0.0}
        cat_stats[cat_key]["pnl"] += pnl
        if won:
            cat_stats[cat_key]["wins"] += 1
        else:
            cat_stats[cat_key]["losses"] += 1

    for trade in trades:
        fill_price = trade.get("effective_price", trade["market_price"])
        position_usd = trade["position_usd"]

        if fill_price <= 0:
            continue

        # Use Polymarket resolution (ground truth)
        won = _check_trade_won(trade, outcomes_by_market)
        if won is not None:
            poly_trade_count += 1
        else:
            key = (trade["city"], trade["target_date"])
            outcome = outcomes_by_key.get(key)
            if outcome and "actual_high_f" in outcome and outcome["actual_high_f"] is not None:
                won = _check_outcome(
                    outcome["actual_high_f"],
                    trade["market_type"],
                    trade["threshold_f"],
                    trade["threshold_hi_f"],
                    trade["side"],
                )
                if won is not None:
                    inferred_trade_count += 1

        if won is None:
            continue

        shares = position_usd / fill_price
        fee = position_usd * TAKER_FEE
        if won:
            pnl = shares * (1.0 - fill_price) - fee
            wins += 1
        else:
            pnl = -position_usd - fee
            losses += 1

        total_pnl += pnl
        trade_pnls.append(pnl)

        # Track by category
        _update_cat(f"side:{trade['side']}", won, pnl)
        _update_cat(f"type:{trade['market_type']}", won, pnl)

        actual_val = 1.0 if won else 0.0
        p_win = trade["model_prob"] if trade["side"] == "yes" else 1.0 - trade["model_prob"]
        brier_scores.append((p_win - actual_val) ** 2)

    total_trades = wins + losses

    # --- Score all predictions (model-level Brier) ---
    all_brier: list[float] = []
    market_brier: list[float] = []
    for pred in predictions:
        market_id = pred.get("market_id", "")
        outcome = outcomes_by_market.get(market_id)

        if outcome and "winner" in outcome:
            winner = outcome["winner"]  # "Yes" or "No"
            our_side = pred["side"].capitalize()
            won = our_side == winner
        else:
            # Fallback to old method for legacy outcomes
            key = (pred["city"], pred["target_date"])
            outcome = outcomes_by_key.get(key)
            if not outcome or "actual_high_f" not in outcome or outcome["actual_high_f"] is None:
                continue
            won = _check_outcome(
                outcome["actual_high_f"],
                pred["market_type"],
                pred["threshold_f"],
                pred["threshold_hi_f"],
                pred["side"],
            )

        actual_val = 1.0 if won else 0.0
        p_win = pred["model_prob"] if pred["side"] == "yes" else 1.0 - pred["model_prob"]
        all_brier.append((p_win - actual_val) ** 2)

        # Market Brier: how well does the market price predict outcomes?
        mkt_p = pred["market_price"] if pred["side"] == "yes" else 1.0 - pred["market_price"]
        market_brier.append((mkt_p - actual_val) ** 2)

    # --- Unique city-date count (effective independent N) ---
    unique_city_dates: set[tuple[str, str]] = set()
    for trade in trades:
        market_id = trade.get("market_id", "")
        if market_id in outcomes_by_market:
            unique_city_dates.add((trade["city"], trade["target_date"]))
        elif (trade["city"], trade["target_date"]) in outcomes_by_key:
            unique_city_dates.add((trade["city"], trade["target_date"]))

    # --- Build result ---
    trade_brier = sum(brier_scores) / len(brier_scores) if brier_scores else None
    model_brier_val = sum(all_brier) / len(all_brier) if all_brier else None
    market_brier_val = sum(market_brier) / len(market_brier) if market_brier else None

    result = {
        "trades_resolved": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate": wins / total_trades if total_trades > 0 else 0.0,
        "total_pnl": round(total_pnl, 2),
        "avg_pnl_per_trade": round(total_pnl / total_trades, 2) if total_trades > 0 else 0.0,
        "trade_brier": round(trade_brier, 4) if trade_brier is not None else None,
        "model_brier": round(model_brier_val, 4) if model_brier_val is not None else None,
        "market_brier": round(market_brier_val, 4) if market_brier_val is not None else None,
        "predictions_scored": len(all_brier),
        "outcomes_available": len(outcomes_by_market) or len(outcomes_by_key),
        "unique_city_dates": len(unique_city_dates),
        "resolution_source": "polymarket",
    }

    # --- Print report ---
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n{'='*60}")
    print(f"  SCORE REPORT  [{ts}]")
    print(f"  Resolution: {poly_trade_count} Polymarket (ground truth), {inferred_trade_count} inferred from temp")
    print(f"{'='*60}")
    print(f"  Outcomes resolved:   {result['outcomes_available']}")
    print(f"  Predictions scored:  {len(all_brier)}")
    print(f"  Independent obs:     {len(unique_city_dates)} unique city-dates")

    if total_trades > 0:
        print(f"\n  --- Paper Trades (fees={TAKER_FEE:.0%} included) ---")
        print(f"  Resolved:  {total_trades} ({wins}W / {losses}L)")
        print(f"  Win rate:  {result['win_rate']:.0%}")
        print(f"  P&L:       ${total_pnl:+.2f}")
        print(f"  Avg P&L:   ${result['avg_pnl_per_trade']:+.2f} per trade")

        # Robustness: P&L excluding best trade
        if len(trade_pnls) >= 2:
            without_best = sorted(trade_pnls)[:-1]
            pnl_excl = sum(without_best)
            print(f"  P&L excl best trade: ${pnl_excl:+.2f}")

        # Consistency
        if len(trade_pnls) >= 5:
            avg_pnl = sum(trade_pnls) / len(trade_pnls)
            std_pnl = (sum((p - avg_pnl) ** 2 for p in trade_pnls) / len(trade_pnls)) ** 0.5
            consistency = avg_pnl / std_pnl if std_pnl > 0 else 0
            print(f"  P&L per trade: ${avg_pnl:+.2f} +/- ${std_pnl:.2f}  (ratio={consistency:.2f})")
    else:
        print(f"\n  No paper trades resolved yet.")

    if trade_brier is not None:
        print(f"\n  --- Brier Scores (lower = better, random = 0.25) ---")
        print(f"  Trade Brier:  {trade_brier:.4f}")
    if model_brier_val is not None:
        print(f"  Model Brier:  {model_brier_val:.4f}  ({len(all_brier)} predictions)")
    if market_brier_val is not None:
        print(f"  Market Brier: {market_brier_val:.4f}")
        if model_brier_val is not None:
            delta = market_brier_val - model_brier_val
            better = "MODEL wins" if delta > 0 else "MARKET wins"
            print(f"  Alpha test:   {better} (delta={delta:+.4f})")

    # --- Per-category breakdown ---
    if cat_stats:
        print(f"\n  --- Breakdown ---")
        for cat_key in sorted(cat_stats):
            s = cat_stats[cat_key]
            total = s["wins"] + s["losses"]
            wr = s["wins"] / total * 100 if total else 0
            print(f"    {cat_key:20s}  {s['wins']}W/{s['losses']}L ({wr:.0f}%)  P&L=${s['pnl']:+.2f}")

    # --- Per-city forecast bias (uses Open-Meteo actual for comparison, if available) ---
    snap_by_key: dict[tuple[str, str], dict] = {}
    for snap in snapshots:
        snap_by_key[(snap["city"], snap["target_date"])] = snap

    city_errors: dict[str, list[float]] = {}
    for key, outcome in outcomes_by_key.items():
        if outcome.get("actual_high_f") is None:
            continue
        snap = snap_by_key.get(key)
        if snap:
            error = snap["ensemble_mean"] - outcome["actual_high_f"]
            city_errors.setdefault(key[0], []).append(error)

    if city_errors:
        print(f"\n  --- Forecast Bias by City (vs Open-Meteo archive, for calibration) ---")
        for city in sorted(city_errors):
            errors = city_errors[city]
            mean_err = sum(errors) / len(errors)
            mae = sum(abs(e) for e in errors) / len(errors)
            print(f"    {city:15s}  bias={mean_err:+.1f}F  MAE={mae:.1f}F  (n={len(errors)})")

    # --- Calibration bins ---
    if len(all_brier) >= 10:
        print(f"\n  --- Calibration (predicted vs actual) ---")
        bins: dict[int, list[float]] = {}
        for pred in predictions:
            market_id = pred.get("market_id", "")
            outcome = outcomes_by_market.get(market_id)

            if outcome and "winner" in outcome:
                winner = outcome["winner"]
                our_side = pred["side"].capitalize()
                won = our_side == winner
            else:
                key = (pred["city"], pred["target_date"])
                outcome_legacy = outcomes_by_key.get(key)
                if not outcome_legacy or "actual_high_f" not in outcome_legacy or outcome_legacy["actual_high_f"] is None:
                    continue
                won = _check_outcome(
                    outcome_legacy["actual_high_f"],
                    pred["market_type"],
                    pred["threshold_f"],
                    pred["threshold_hi_f"],
                    pred["side"],
                )

            actual_val = 1.0 if won else 0.0
            p_win = pred["model_prob"] if pred["side"] == "yes" else 1.0 - pred["model_prob"]
            bin_idx = min(9, int(p_win * 10))
            bins.setdefault(bin_idx, []).append(actual_val)

        for b in range(10):
            if b in bins and bins[b]:
                actual_freq = sum(bins[b]) / len(bins[b])
                count = len(bins[b])
                print(f"    {b*10:2d}-{b*10+10:2d}%: actual={actual_freq:.0%}  (n={count})")

    print(f"{'='*60}\n")
    return result


# ---------------------------------------------------------------------------
# Convenience: full backtest cycle
# ---------------------------------------------------------------------------


def run_backtest_scan(signals: list, ranked: list, max_city_date_exposure: float = 50.0, max_daily_exposure: float = 200.0) -> None:
    """Log predictions and paper trades from a completed scan.

    Called from main.py after scan() produces signals.
    Deduplicates by (market_id, target_date) to prevent double-logging
    when --backtest runs multiple times in one day.

    Args:
        signals: All signals (pre-depth-check) with noaa_prob set.
        ranked: Final fillable signals (post-depth-check, ranked).
        max_city_date_exposure: Max USD per city-date pair.
    """
    # Load existing keys to deduplicate
    existing_preds = _load_jsonl(PREDICTIONS)
    existing_trades = _load_jsonl(PAPER_TRADES)
    seen_pred_keys: set[tuple[str, str]] = {
        (r["market_id"], r["target_date"]) for r in existing_preds
    }
    seen_trade_keys: set[tuple[str, str]] = {
        (r["market_id"], r["target_date"]) for r in existing_trades
    }

    # Log all evaluated signals as predictions (deduplicated)
    logged_preds = 0
    skipped_preds = 0
    for s in signals:
        key = (s.contract.market_id, s.contract.date)
        if key in seen_pred_keys:
            skipped_preds += 1
            continue
        log_prediction(
            city=s.contract.city,
            target_date=s.contract.date,
            market_type=s.contract.market_type,
            threshold_f=s.contract.threshold_f,
            threshold_hi_f=s.contract.threshold_hi_f,
            model_prob=s.noaa_prob,
            market_price=s.market_price,
            edge=s.edge,
            side=s.side,
            market_id=s.contract.market_id,
        )
        seen_pred_keys.add(key)
        logged_preds += 1

    # Log fillable signals as paper trades (deduplicated, city-date capped)
    logged_trades = 0
    skipped_trades = 0
    capped_trades = 0
    city_date_exposure: dict[tuple[str, str], float] = {}
    daily_exposure: dict[str, float] = {}
    for s in ranked:
        key = (s.contract.market_id, s.contract.date)
        if key in seen_trade_keys:
            skipped_trades += 1
            continue
        cd_key = (s.contract.city, s.contract.date)
        current = city_date_exposure.get(cd_key, 0.0)
        remaining = max_city_date_exposure - current
        if remaining <= 0:
            capped_trades += 1
            continue
        if s.suggested_amount > remaining:
            s.suggested_amount = round(remaining, 2)
            capped_trades += 1

        # Daily aggregate exposure cap
        day = s.contract.date
        day_current = daily_exposure.get(day, 0.0)
        day_remaining = max_daily_exposure - day_current
        if day_remaining <= 0:
            capped_trades += 1
            continue
        if s.suggested_amount > day_remaining:
            s.suggested_amount = round(day_remaining, 2)
            capped_trades += 1

        log_paper_trade(s)
        city_date_exposure[cd_key] = current + s.suggested_amount
        daily_exposure[day] = day_current + s.suggested_amount
        seen_trade_keys.add(key)
        logged_trades += 1

    skipped_msg = ""
    if skipped_preds or skipped_trades:
        skipped_msg = f" (skipped {skipped_preds} dup preds, {skipped_trades} dup trades)"
    cap_msg = f", {capped_trades} city-date capped" if capped_trades else ""
    print(f"\n  Logged {logged_preds} predictions, {logged_trades} paper trades to state/{skipped_msg}{cap_msg}")


def run_backtest_cycle(resolve: bool = True, score: bool = True) -> None:
    """Run resolution and scoring (scan logging is handled separately).

    Args:
        resolve: Whether to resolve past outcomes.
        score: Whether to compute and print scores.
    """
    if resolve:
        print("\n  Resolving past outcomes...")
        n = resolve_outcomes(days_back=5)
        print(f"  {n} new outcomes resolved.")

    if score:
        score_predictions()
