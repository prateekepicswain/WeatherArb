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

from config import CITY_COORDS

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
        if line.strip():
            records.append(json.loads(line))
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
) -> None:
    """Log the ensemble forecast state for a city/date pair."""
    _append_jsonl(FORECAST_SNAPSHOTS, {
        "ts": _ts(),
        "city": city,
        "target_date": target_date,
        "ensemble_mean": round(ensemble_mean, 1),
        "ensemble_std": round(ensemble_std, 1),
        "member_count": member_count,
        "unit": "fahrenheit",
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
        "market_price": round(signal.market_price, 4),
        "edge": round(signal.edge, 4),
        "side": signal.side,
        "position_usd": round(signal.suggested_amount, 2),
        "effective_price": round(signal.effective_price, 4) if signal.effective_price else signal.market_price,
        "slippage": round(signal.slippage, 4) if signal.slippage else 0.0,
        "depth_available": round(signal.depth_available, 2) if signal.depth_available else None,
        "confidence": signal.confidence,
        "market_id": c.market_id,
    })


# ---------------------------------------------------------------------------
# Outcome resolution
# ---------------------------------------------------------------------------


def fetch_actual_temperature(
    city: str,
    target_date: date,
    timeout: float = 10.0,
) -> float | None:
    """Fetch observed daily max from Open-Meteo Archive API.

    The archive API typically has ~24h lag.  Returns temperature in
    Fahrenheit, or None if data is unavailable.
    """
    coords = CITY_COORDS.get(city)
    if not coords:
        return None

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
        return None

    daily = data.get("daily", {})
    temps = daily.get("temperature_2m_max", [])
    if temps and temps[0] is not None:
        return float(temps[0])
    return None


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


def resolve_outcomes(days_back: int = 5) -> int:
    """Fetch actual temperatures for recent dates and log outcomes.

    Only resolves (city, date) pairs that appear in predictions.jsonl
    and haven't already been resolved.  Returns count of new resolutions.
    """
    predictions = _load_jsonl(PREDICTIONS)
    if not predictions:
        logger.info("No predictions to resolve.")
        return 0

    # Unique (city, date) pairs from predictions
    pred_keys: set[tuple[str, str]] = set()
    for rec in predictions:
        pred_keys.add((rec["city"], rec["target_date"]))

    # Already resolved
    existing: set[tuple[str, str]] = set()
    for rec in _load_jsonl(OUTCOMES):
        existing.add((rec["city"], rec["target_date"]))

    today = date.today()
    resolved = 0

    for city, date_str in sorted(pred_keys):
        if (city, date_str) in existing:
            continue

        target = date.fromisoformat(date_str)

        # Only try to resolve dates that have passed (with 1-day buffer for archive lag)
        if target >= today:
            continue

        actual = fetch_actual_temperature(city, target)
        if actual is None:
            continue

        _append_jsonl(OUTCOMES, {
            "ts": _ts(),
            "city": city,
            "target_date": date_str,
            "actual_high_f": round(actual, 1),
            "source": "open-meteo-archive",
        })

        print(f"  RESOLVED: {city} {date_str} = {actual:.1f}F")
        resolved += 1

    return resolved


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def score_predictions() -> dict | None:
    """Score paper trades and predictions against outcomes.

    Returns a metrics dict, or None if insufficient data.
    Prints a formatted report to stdout.
    """
    outcomes_by_key: dict[tuple[str, str], dict] = {}
    for rec in _load_jsonl(OUTCOMES):
        outcomes_by_key[(rec["city"], rec["target_date"])] = rec

    trades = _load_jsonl(PAPER_TRADES)
    predictions = _load_jsonl(PREDICTIONS)

    if not outcomes_by_key:
        print("\n  No outcomes resolved yet. Run again after target dates have passed.")
        return None

    # --- Score paper trades ---
    wins = 0
    losses = 0
    total_pnl = 0.0
    brier_scores: list[float] = []

    for trade in trades:
        key = (trade["city"], trade["target_date"])
        outcome = outcomes_by_key.get(key)
        if not outcome:
            continue

        actual_f = outcome["actual_high_f"]
        fill_price = trade.get("effective_price", trade["market_price"])
        position_usd = trade["position_usd"]

        if fill_price <= 0:
            continue

        won = _check_outcome(
            actual_f,
            trade["market_type"],
            trade["threshold_f"],
            trade["threshold_hi_f"],
            trade["side"],
        )

        shares = position_usd / fill_price
        if won:
            pnl = shares * (1.0 - fill_price)
            wins += 1
        else:
            pnl = -position_usd
            losses += 1

        total_pnl += pnl

        actual_val = 1.0 if won else 0.0
        # Use P(our side wins) for Brier: model_prob for YES, 1-model_prob for NO
        p_win = trade["model_prob"] if trade["side"] == "yes" else 1.0 - trade["model_prob"]
        brier_scores.append((p_win - actual_val) ** 2)

    total_trades = wins + losses

    # --- Score all predictions (model-level Brier) ---
    all_brier: list[float] = []
    for pred in predictions:
        key = (pred["city"], pred["target_date"])
        outcome = outcomes_by_key.get(key)
        if not outcome:
            continue

        actual_f = outcome["actual_high_f"]
        won = _check_outcome(
            actual_f,
            pred["market_type"],
            pred["threshold_f"],
            pred["threshold_hi_f"],
            pred["side"],
        )

        actual_val = 1.0 if won else 0.0
        p_win = pred["model_prob"] if pred["side"] == "yes" else 1.0 - pred["model_prob"]
        all_brier.append((p_win - actual_val) ** 2)

    # --- Build result ---
    trade_brier = sum(brier_scores) / len(brier_scores) if brier_scores else None
    model_brier = sum(all_brier) / len(all_brier) if all_brier else None

    result = {
        "trades_resolved": total_trades,
        "wins": wins,
        "losses": losses,
        "win_rate": wins / total_trades if total_trades > 0 else 0.0,
        "total_pnl": round(total_pnl, 2),
        "avg_pnl_per_trade": round(total_pnl / total_trades, 2) if total_trades > 0 else 0.0,
        "trade_brier": round(trade_brier, 4) if trade_brier is not None else None,
        "model_brier": round(model_brier, 4) if model_brier is not None else None,
        "predictions_scored": len(all_brier),
        "outcomes_available": len(outcomes_by_key),
    }

    # --- Print report ---
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n{'='*60}")
    print(f"  SCORE REPORT  [{ts}]")
    print(f"{'='*60}")
    print(f"  Outcomes resolved:   {len(outcomes_by_key)}")
    print(f"  Predictions scored:  {len(all_brier)}")

    if total_trades > 0:
        print(f"\n  --- Paper Trades ---")
        print(f"  Resolved:  {total_trades} ({wins}W / {losses}L)")
        print(f"  Win rate:  {result['win_rate']:.0%}")
        print(f"  P&L:       ${total_pnl:+.2f}")
        print(f"  Avg P&L:   ${result['avg_pnl_per_trade']:+.2f} per trade")
    else:
        print(f"\n  No paper trades resolved yet.")

    if trade_brier is not None:
        print(f"\n  --- Brier Scores (lower = better, random = 0.25) ---")
        print(f"  Trade Brier:  {trade_brier:.4f}")
    if model_brier is not None:
        print(f"  Model Brier:  {model_brier:.4f}  ({len(all_brier)} predictions)")

    # --- Calibration bins ---
    if len(all_brier) >= 10:
        print(f"\n  --- Calibration (predicted vs actual) ---")
        bins: dict[int, list[float]] = {}
        for pred in predictions:
            key = (pred["city"], pred["target_date"])
            outcome = outcomes_by_key.get(key)
            if not outcome:
                continue
            actual_f = outcome["actual_high_f"]
            won = _check_outcome(
                actual_f,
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


def run_backtest_scan(signals: list, ranked: list) -> None:
    """Log predictions and paper trades from a completed scan.

    Called from main.py after scan() produces signals.

    Args:
        signals: All signals (pre-depth-check) with noaa_prob set.
        ranked: Final fillable signals (post-depth-check, ranked).
    """
    # Log all evaluated signals as predictions
    logged_preds = 0
    for s in signals:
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
        logged_preds += 1

    # Log fillable signals as paper trades
    logged_trades = 0
    for s in ranked:
        log_paper_trade(s)
        logged_trades += 1

    print(f"\n  Logged {logged_preds} predictions, {logged_trades} paper trades to state/")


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
