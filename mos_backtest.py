#!/usr/bin/env python3
"""MOS historical backtest — validate MOS accuracy against Polymarket resolutions.

Loads resolved outcomes from state/outcomes.jsonl, fetches historical MOS
forecasts, and computes accuracy metrics. Use output to calibrate MOS_SIGMA_F.

Usage:
    python mos_backtest.py              # backtest against resolved outcomes
    python mos_backtest.py --sigma-sweep # sweep sigma values to find optimal
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

from config import CITY_ICAO, MOS_SIGMA_F
from noaa import fetch_mos_forecast, prob_exceedance_gaussian, prob_range_gaussian

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mos_backtest")

STATE_DIR = Path(__file__).parent / "state"
OUTCOMES = STATE_DIR / "outcomes.jsonl"
PREDICTIONS = STATE_DIR / "predictions.jsonl"


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text().strip().split("\n"):
        if line.strip():
            records.append(json.loads(line))
    return records


def get_us_cities() -> set[str]:
    """Return set of US city names (K-prefix ICAO)."""
    return {city for city, icao in CITY_ICAO.items() if icao.startswith("K")}


def run_backtest(sigma_override: float | None = None) -> dict:
    """Run MOS backtest against resolved Polymarket outcomes.

    For each resolved US city-date, fetches the MOS forecast from 2 days prior
    and computes forecast error and Brier scores.
    """
    sigma = sigma_override or MOS_SIGMA_F
    outcomes = load_jsonl(OUTCOMES)
    predictions = load_jsonl(PREDICTIONS)
    us_cities = get_us_cities()

    if not outcomes:
        print("No outcomes found in state/outcomes.jsonl")
        return {}

    # Index predictions by market_id for threshold info
    pred_by_market: dict[str, dict] = {}
    for p in predictions:
        mid = p.get("market_id", "")
        if mid:
            pred_by_market[mid] = p

    results: list[dict] = []
    errors: list[float] = []
    brier_scores: list[float] = []
    city_errors: dict[str, list[float]] = {}

    for outcome in outcomes:
        city = outcome.get("city", "")
        if city not in us_cities:
            continue

        target_date = outcome.get("target_date", "")
        winner = outcome.get("winner")  # "Yes" or "No"
        actual_f = outcome.get("actual_high_f")
        market_id = outcome.get("market_id", "")

        if not winner or not target_date:
            continue

        icao = CITY_ICAO[city]

        # Fetch MOS for 2 days prior (what we would have had at decision time)
        try:
            target = date.fromisoformat(target_date)
            runtime = (target - timedelta(days=2)).strftime("%Y-%m-%dT12:00:00Z")
            mos_data = fetch_mos_forecast(icao, runtime=runtime)
        except (RuntimeError, ValueError) as e:
            logger.warning("MOS fetch failed for %s %s: %s", city, target_date, e)
            continue

        if target_date not in mos_data:
            logger.debug("MOS has no forecast for %s %s (runtime=%s)", city, target_date, runtime)
            continue

        mos_high = mos_data[target_date]

        # Compute forecast error if actual temp available
        if actual_f is not None:
            error = mos_high - actual_f
            errors.append(error)
            city_errors.setdefault(city, []).append(error)

        # Compute Brier score using prediction thresholds
        pred = pred_by_market.get(market_id)
        if pred:
            threshold = pred["threshold_f"]
            market_type = pred["market_type"]
            threshold_hi = pred.get("threshold_hi_f")
            side = pred["side"]

            if market_type == "exceedance":
                mos_prob = prob_exceedance_gaussian(mos_high, sigma, threshold)
            elif market_type in ("range", "exact") and threshold_hi is not None:
                mos_prob = prob_range_gaussian(mos_high, sigma, threshold, threshold_hi)
            else:
                continue

            # Determine actual outcome from winner
            yes_won = winner == "Yes"
            actual_val = 1.0 if yes_won else 0.0

            # Brier score from perspective of YES
            p_yes = mos_prob if side == "yes" else 1.0 - mos_prob
            brier = (p_yes - actual_val) ** 2
            brier_scores.append(brier)

            results.append({
                "city": city,
                "date": target_date,
                "mos_high": mos_high,
                "actual_f": actual_f,
                "error": round(mos_high - actual_f, 1) if actual_f else None,
                "threshold": threshold,
                "market_type": market_type,
                "mos_prob": round(mos_prob, 4),
                "winner": winner,
                "brier": round(brier, 4),
            })

    # Print report
    print(f"\n{'='*60}")
    print(f"  MOS BACKTEST REPORT  (sigma={sigma:.1f})")
    print(f"{'='*60}")
    print(f"  US outcomes found:  {sum(1 for o in outcomes if o.get('city') in us_cities)}")
    print(f"  MOS forecasts matched: {len(results)}")

    if errors:
        mae = sum(abs(e) for e in errors) / len(errors)
        mean_bias = sum(errors) / len(errors)
        print(f"\n  --- Forecast Accuracy ---")
        print(f"  MAE:  {mae:.1f}°F")
        print(f"  Bias: {mean_bias:+.1f}°F  (positive = MOS runs hot)")
        print(f"  N:    {len(errors)}")

    if city_errors:
        print(f"\n  --- Per-City Errors ---")
        for city in sorted(city_errors):
            errs = city_errors[city]
            mae = sum(abs(e) for e in errs) / len(errs)
            bias = sum(errs) / len(errs)
            print(f"    {city:15s}  MAE={mae:.1f}F  bias={bias:+.1f}F  (n={len(errs)})")

    if brier_scores:
        mean_brier = sum(brier_scores) / len(brier_scores)
        print(f"\n  --- Brier Score ---")
        print(f"  MOS Brier: {mean_brier:.4f}  (n={len(brier_scores)})")
        print(f"  (random = 0.2500, perfect = 0.0000)")

    if results:
        print(f"\n  --- Individual Results ---")
        for r in results:
            err_str = f"err={r['error']:+.1f}F" if r['error'] is not None else "err=N/A"
            print(
                f"    {r['city']:12s} {r['date']}  MOS={r['mos_high']:.0f}F  "
                f"{err_str}  P={r['mos_prob']:.2f}  winner={r['winner']}  "
                f"brier={r['brier']:.4f}"
            )

    print(f"{'='*60}\n")

    return {
        "mae": sum(abs(e) for e in errors) / len(errors) if errors else None,
        "bias": sum(errors) / len(errors) if errors else None,
        "brier": sum(brier_scores) / len(brier_scores) if brier_scores else None,
        "n_errors": len(errors),
        "n_brier": len(brier_scores),
        "sigma": sigma,
    }


def sigma_sweep() -> None:
    """Sweep sigma values to find optimal MOS_SIGMA_F."""
    print("\n  --- SIGMA SWEEP ---")
    print(f"  {'Sigma':>6s}  {'Brier':>8s}  {'N':>4s}")
    print(f"  {'-'*6}  {'-'*8}  {'-'*4}")

    best_sigma = MOS_SIGMA_F
    best_brier = float("inf")

    for sigma_10x in range(10, 80, 5):  # 1.0 to 7.5 in 0.5 steps
        sigma = sigma_10x / 10.0
        result = run_backtest(sigma_override=sigma)
        brier = result.get("brier")
        n = result.get("n_brier", 0)
        if brier is not None:
            print(f"  {sigma:6.1f}  {brier:8.4f}  {n:4d}")
            if brier < best_brier:
                best_brier = brier
                best_sigma = sigma

    print(f"\n  Optimal sigma: {best_sigma:.1f} (Brier={best_brier:.4f})")
    print(f"  Current MOS_SIGMA_F: {MOS_SIGMA_F:.1f}")
    if abs(best_sigma - MOS_SIGMA_F) > 0.3:
        print(f"  >>> Consider updating MOS_SIGMA_F to {best_sigma:.1f} in config.py")


def main() -> None:
    parser = argparse.ArgumentParser(description="MOS historical backtest")
    parser.add_argument("--sigma-sweep", action="store_true",
                        help="Sweep sigma values to find optimal")
    parser.add_argument("--sigma", type=float, default=None,
                        help="Override sigma value for single run")
    args = parser.parse_args()

    if args.sigma_sweep:
        sigma_sweep()
    else:
        run_backtest(sigma_override=args.sigma)


if __name__ == "__main__":
    main()
