#!/usr/bin/env python3
"""WeatherArb: Comprehensive analysis and instant validation.

Runs three analyses:
1. Same-day resolution — checks actual temps for today's signals (Asia/Europe already done)
2. Full landscape — ALL contracts with model vs market probabilities
3. Historical validation — GFS ensemble accuracy over past 7 days

Usage:
    python analyze.py
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta

import httpx

from config import CITY_COORDS, CITY_TIERS, Config
from dotenv import load_dotenv
from noaa import (
    compute_exceedance_prob,
    compute_range_prob,
    estimate_probability,
    fetch_ensemble,
)
from scanner import discover_clob_weather_contracts
from strategy import evaluate_contract
from backtest import (
    _check_outcome,
    _load_jsonl,
    fetch_actual_temperature,
    PREDICTIONS,
    PAPER_TRADES,
)


# ---------------------------------------------------------------------------
# Real-time temperature (Open-Meteo forecast API — includes today's observed)
# ---------------------------------------------------------------------------

def fetch_realtime_high(city: str) -> float | None:
    """Get today's max temp: try archive first, then forecast API (has today's obs)."""
    coords = CITY_COORDS.get(city)
    if not coords:
        return None

    # Try archive first (works for cities where the day is fully over)
    actual = fetch_actual_temperature(city, date.today())
    if actual is not None:
        return actual

    # Fallback: forecast API with past_days shows today's observed max so far
    try:
        resp = httpx.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": coords[0],
                "longitude": coords[1],
                "daily": "temperature_2m_max",
                "past_days": 1,
                "forecast_days": 1,
                "temperature_unit": "fahrenheit",
            },
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()
        daily = data.get("daily", {})
        temps = daily.get("temperature_2m_max", [])
        dates = daily.get("time", [])
        today_str = date.today().isoformat()
        for d, t in zip(dates, temps):
            if d == today_str and t is not None:
                return float(t)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Analysis 1: Same-day resolution
# ---------------------------------------------------------------------------

def analyze_same_day() -> dict[str, float]:
    """Check actual temps for today's predictions and score them."""
    today = date.today().isoformat()
    preds = _load_jsonl(PREDICTIONS)
    trades = _load_jsonl(PAPER_TRADES)

    today_preds = [p for p in preds if p["target_date"] == today]
    today_trades = [t for t in trades if t["target_date"] == today]

    if not today_preds:
        print("  No predictions for today.")
        return {}

    cities = sorted(set(p["city"] for p in today_preds))
    actuals: dict[str, float] = {}

    print(f"\n{'='*70}")
    print(f"  SAME-DAY RESOLUTION — {today}")
    print(f"{'='*70}")
    print(f"  Fetching actual/current high temps for {len(cities)} cities...\n")

    for city in cities:
        temp = fetch_realtime_high(city)
        if temp is not None:
            actuals[city] = temp
            print(f"  {city:20s}: {temp:.1f}°F  ✓")
        else:
            print(f"  {city:20s}: not yet available")

    if not actuals:
        print("\n  No actuals available yet. Try again later today.")
        return actuals

    # Score today's trades against actuals
    wins = losses = 0
    pnl = 0.0

    print(f"\n  {'City':15s} {'Thresh':>7s} {'Side':>4s} {'Model':>6s} {'Mkt':>5s} "
          f"{'Actual':>7s} {'Result':>6s} {'P&L':>8s}")
    print(f"  {'-'*62}")

    for t in today_trades:
        city = t["city"]
        if city not in actuals:
            continue

        actual_f = actuals[city]
        won = _check_outcome(
            actual_f, t["market_type"],
            t["threshold_f"], t["threshold_hi_f"], t["side"],
        )
        fill_price = t.get("effective_price", t["market_price"])
        position = t["position_usd"]

        if fill_price <= 0:
            continue

        if won:
            trade_pnl = (position / fill_price) * (1.0 - fill_price)
            wins += 1
        else:
            trade_pnl = -position
            losses += 1
        pnl += trade_pnl

        thresh_str = f"{t['threshold_f']:.0f}F"
        if t["market_type"] in ("range", "exact"):
            thresh_str = f"{t['threshold_f']:.0f}-{t['threshold_hi_f']:.0f}"

        print(f"  {city:15s} {thresh_str:>7s} {t['side'].upper():>4s} "
              f"{t['model_prob']:>6.2f} {t['market_price']:>5.2f} "
              f"{actual_f:>7.1f} {'WIN' if won else 'LOSS':>6s} "
              f"${trade_pnl:>+7.2f}")

    total = wins + losses
    if total > 0:
        print(f"\n  Results: {wins}W / {losses}L ({wins/total:.0%} win rate)")
        print(f"  P&L: ${pnl:+.2f} on ${sum(t['position_usd'] for t in today_trades if t['city'] in actuals):.2f} risked")

        # Quick Brier on resolved trades
        brier_scores = []
        for t in today_trades:
            if t["city"] not in actuals:
                continue
            actual_f = actuals[t["city"]]
            won = _check_outcome(actual_f, t["market_type"], t["threshold_f"], t["threshold_hi_f"], t["side"])
            actual_val = 1.0 if won else 0.0
            brier_scores.append((t["model_prob"] - actual_val) ** 2)
        if brier_scores:
            brier = sum(brier_scores) / len(brier_scores)
            print(f"  Brier score: {brier:.4f} (< 0.25 = better than random)")

    return actuals


# ---------------------------------------------------------------------------
# Analysis 2: Full contract landscape
# ---------------------------------------------------------------------------

def analyze_full_landscape():
    """Show ALL contracts with model probabilities — not just edges."""
    load_dotenv()
    config = Config.from_env()

    print(f"\n{'='*70}")
    print(f"  FULL CONTRACT LANDSCAPE — {date.today()}")
    print(f"{'='*70}")

    contracts = discover_clob_weather_contracts()

    if not contracts:
        print("  No contracts found.")
        return

    # Categorize
    by_type: dict[str, int] = {}
    by_date: dict[str, int] = {}
    edge_contracts = []
    all_rows = []

    for c in contracts:
        by_type[c.market_type] = by_type.get(c.market_type, 0) + 1
        by_date[c.date] = by_date.get(c.date, 0) + 1

        if c.city not in CITY_COORDS:
            all_rows.append((c, None, None, None, "no coords"))
            continue

        try:
            kwargs: dict = {
                "city": c.city, "date": c.date,
                "threshold": c.threshold_f,
                "city_coords": CITY_COORDS,
                "market_type": c.market_type,
                "bias_f": config.warm_bias_f,
            }
            if c.market_type in ("range", "exact"):
                kwargs["threshold_hi"] = c.threshold_hi_f
            model_prob = estimate_probability(**kwargs)
        except ValueError as e:
            all_rows.append((c, None, None, None, str(e)[:30]))
            continue

        yes_edge = model_prob - c.yes_price
        no_edge = (1 - model_prob) - c.no_price
        if yes_edge >= no_edge:
            edge, side = yes_edge, "YES"
        else:
            edge, side = no_edge, "NO"

        all_rows.append((c, model_prob, edge, side, None))

        if edge >= config.min_edge:
            signal = evaluate_contract(c, model_prob, config)
            if signal:
                edge_contracts.append(signal)

    # Sort by edge descending
    all_rows.sort(key=lambda r: -(r[2] or -1))

    print(f"\n  {len(contracts)} contracts | by type: {by_type} | by date: {dict(sorted(by_date.items()))}")
    print(f"\n  {'City':15s} {'Date':>10s} {'Type':>6s} {'Thresh':>8s} "
          f"{'YES':>5s} {'Model':>6s} {'Edge':>6s} {'Side':>4s} {'Tier':>4s}")
    print(f"  {'-'*70}")

    for c, model_prob, edge, side, err in all_rows:
        tier = CITY_TIERS.get(c.city, "?")
        thresh_str = f"{c.threshold_f:.0f}F"
        if c.market_type in ("range", "exact"):
            thresh_str = f"{c.threshold_f:.0f}-{c.threshold_hi_f:.0f}"

        if err:
            print(f"  {c.city:15s} {c.date:>10s} {c.market_type[:6]:>6s} "
                  f"{thresh_str:>8s} {c.yes_price:>5.2f} {'—':>6s} "
                  f"{'—':>6s} {'—':>4s} {tier:>4s}  [{err}]")
        else:
            marker = " ***" if edge >= 0.25 else " **" if edge >= 0.15 else ""
            print(f"  {c.city:15s} {c.date:>10s} {c.market_type[:6]:>6s} "
                  f"{thresh_str:>8s} {c.yes_price:>5.2f} {model_prob:>6.2f} "
                  f"{edge:>+5.2f}{side[0]} {tier:>4s}{marker}")

    # Position sizing summary for edge contracts
    if edge_contracts:
        total_capital = sum(s.suggested_amount for s in edge_contracts)
        total_ev = sum(s.suggested_amount * s.ev for s in edge_contracts)
        avg_edge = statistics.mean(s.edge for s in edge_contracts)

        print(f"\n  --- Edge Summary ---")
        print(f"  Signals with edge >= {config.min_edge}: {len(edge_contracts)}")
        print(f"  Total capital needed: ${total_capital:.2f}")
        print(f"  Weighted avg edge: {avg_edge:.2f}")
        print(f"  Est. EV (pre-depth): ${total_ev:.2f}")


# ---------------------------------------------------------------------------
# Analysis 3: Historical model validation
# ---------------------------------------------------------------------------

def analyze_historical_accuracy(days_back: int = 7):
    """Check GFS ensemble accuracy against archive actuals."""
    config = Config.from_env()
    bias_f = config.warm_bias_f
    today = date.today()

    print(f"\n{'='*70}")
    print(f"  HISTORICAL MODEL VALIDATION — past {days_back} days")
    print(f"{'='*70}")

    # Part A: Collect archive actuals for all cities, past N days
    print(f"\n  Fetching archive actuals for {len(CITY_COORDS)} cities x {days_back} days...")

    observations: list[dict] = []
    for city in sorted(CITY_COORDS.keys()):
        for days_ago in range(1, days_back + 1):
            target = today - timedelta(days=days_ago)
            actual = fetch_actual_temperature(city, target)
            if actual is not None:
                observations.append({
                    "city": city,
                    "date": target.isoformat(),
                    "actual_f": actual,
                    "tier": CITY_TIERS.get(city, "C"),
                })

    if not observations:
        print("  No historical data available from archive API.")
        return

    print(f"  Retrieved {len(observations)} city-day observations")

    # Part B: Temperature stats per city
    city_temps: dict[str, list[float]] = {}
    for o in observations:
        city_temps.setdefault(o["city"], []).append(o["actual_f"])

    print(f"\n  {'City':15s} {'n':>3s} {'Mean':>6s} {'Min':>5s} {'Max':>5s} "
          f"{'Std':>5s} {'Tier':>4s}")
    print(f"  {'-'*45}")

    for city in sorted(city_temps.keys()):
        temps = city_temps[city]
        mean = statistics.mean(temps)
        std = statistics.stdev(temps) if len(temps) > 1 else 0
        tier = CITY_TIERS.get(city, "?")
        print(f"  {city:15s} {len(temps):>3d} {mean:>6.1f} {min(temps):>5.1f} "
              f"{max(temps):>5.1f} {std:>5.1f} {tier:>4s}")

    # Part C: Ensemble day-0 accuracy — compare today's ensemble forecast vs actual
    print(f"\n  --- Ensemble Day-0 Accuracy ({today}) ---")
    print(f"  Comparing bias-corrected ensemble mean vs actual/current high temp\n")
    print(f"  {'City':15s} {'Ensemble':>8s} {'Actual':>7s} {'Error':>7s}")
    print(f"  {'-'*40}")

    errors: list[dict] = []
    for city in sorted(CITY_COORDS.keys()):
        try:
            raw = fetch_ensemble(*CITY_COORDS[city])
            day0_idx = None
            for i, d in enumerate(raw["dates"]):
                if d == today.isoformat():
                    day0_idx = i
                    break
            if day0_idx is None:
                continue
            members = raw["members"][day0_idx]
            corrected = [v - bias_f for v in members]
            ens_mean = statistics.mean(corrected)
        except Exception:
            continue

        actual = fetch_realtime_high(city)
        if actual is None:
            continue

        error = ens_mean - actual
        errors.append({
            "city": city, "error": error,
            "ensemble": ens_mean, "actual": actual,
            "tier": CITY_TIERS.get(city, "C"),
        })
        print(f"  {city:15s} {ens_mean:>8.1f} {actual:>7.1f} {error:>+7.1f}")

    if errors:
        mae = statistics.mean(abs(e["error"]) for e in errors)
        bias = statistics.mean(e["error"] for e in errors)
        rmse = (statistics.mean(e["error"] ** 2 for e in errors)) ** 0.5

        print(f"\n  Overall: MAE={mae:.1f}F  Bias={bias:+.1f}F  RMSE={rmse:.1f}F  (n={len(errors)})")
        print(f"  (After {bias_f}F bias correction)")

        # Breakdown by tier
        for tier_name in ("A", "B", "C"):
            tier_errors = [e for e in errors if e["tier"] == tier_name]
            if tier_errors:
                t_mae = statistics.mean(abs(e["error"]) for e in tier_errors)
                t_bias = statistics.mean(e["error"] for e in tier_errors)
                print(f"  Tier {tier_name}: MAE={t_mae:.1f}F  Bias={t_bias:+.1f}F  (n={len(tier_errors)})")

    # Part D: Model calibration check using exceedance probabilities
    # For each observation, compute what our model CURRENTLY says for various thresholds
    # vs what actually happened. This tests: "when we say 70% chance of exceeding X, does it happen ~70% of the time?"
    print(f"\n  --- Exceedance Calibration (day-0, today only) ---")

    buckets: dict[int, list[float]] = {}  # bucket -> [1.0 if exceeded, 0.0 if not]

    for e in errors:
        city = e["city"]
        actual = e["actual"]
        # Test at several thresholds around the actual temp
        for offset in range(-15, 16, 5):
            threshold = round(actual + offset)
            try:
                raw = fetch_ensemble(*CITY_COORDS[city])
                day0_idx = None
                for i, d in enumerate(raw["dates"]):
                    if d == today.isoformat():
                        day0_idx = i
                        break
                if day0_idx is None:
                    continue
                members = raw["members"][day0_idx]
                corrected = [v - bias_f for v in members]
                model_prob = compute_exceedance_prob(corrected, threshold)
            except Exception:
                continue

            bucket = min(9, int(model_prob * 10))
            exceeded = 1.0 if actual >= threshold else 0.0
            buckets.setdefault(bucket, []).append(exceeded)

    if buckets:
        print(f"\n  {'Predicted':>10s} {'Actual':>8s} {'n':>5s} {'Gap':>6s}")
        print(f"  {'-'*32}")
        for b in range(10):
            if b in buckets and buckets[b]:
                predicted_lo = b * 10
                predicted_hi = predicted_lo + 10
                actual_rate = sum(buckets[b]) / len(buckets[b])
                midpoint = (predicted_lo + predicted_hi) / 200  # as fraction
                gap = actual_rate - midpoint
                print(f"  {predicted_lo:>3d}-{predicted_hi:>3d}% "
                      f"{actual_rate:>7.0%} {len(buckets[b]):>5d} "
                      f"{gap:>+5.0%}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    load_dotenv()

    print("\n" + "=" * 70)
    print("  WEATHERARB — COMPREHENSIVE ANALYSIS")
    print("=" * 70)

    actuals = analyze_same_day()
    analyze_full_landscape()
    analyze_historical_accuracy(days_back=7)

    print(f"\n{'='*70}")
    print("  DONE")
    print(f"{'='*70}\n")
