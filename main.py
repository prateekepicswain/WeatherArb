"""WeatherArb — weather contract arbitrage via NOAA ensemble forecasts.

Usage:
    python main.py              # Scan for opportunities and display signals
    python main.py --trade      # Scan and execute paper trades on signals
    python main.py --import     # Import external weather markets first, then scan
"""

from __future__ import annotations

import argparse
import logging
import sys

from simmer_sdk import SimmerClient

from backtest import log_forecast_snapshot, refresh_outcome_temps, run_backtest_cycle, run_backtest_scan, score_predictions
from config import CITY_BIAS_F, CITY_COORDS, CITY_ICAO, MOS_SIGMA_F, Config
from noaa import estimate_probability, fetch_mos_forecast, get_forecast, get_forecast_sigma
from scanner import discover_weather_contracts, discover_clob_weather_contracts, import_and_discover
from strategy import apply_depth_constraints, evaluate_contract, format_signal_table, rank_signals

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("weatherarb")


def build_client(config: Config) -> SimmerClient:
    """Initialise a SimmerClient from config."""
    live = config.mode == "live"
    return SimmerClient(
        api_key=config.simmer_api_key,
        venue=config.venue,
        private_key=config.wallet_private_key or None,
        live=live,
        starting_balance=config.bankroll,
    )


def scan(config: Config, do_import: bool = False, use_clob: bool = False) -> list | None:
    """Scan for weather contracts, compare to NOAA, and display signals."""

    # --- Discover contracts ---
    if use_clob:
        logger.info("Discovering weather contracts via CLOB API...")
        contracts = discover_clob_weather_contracts()
    else:
        client = build_client(config)
        logger.info("Discovering weather contracts via simmer (import=%s)...", do_import)
        if do_import:
            contracts = import_and_discover(client, min_volume=config.min_volume)
        else:
            contracts = discover_weather_contracts(client, min_volume=config.min_volume)

    if not contracts:
        logger.info("No weather contracts found.")
        return None

    logger.info("Found %d weather contracts.", len(contracts))
    for c in contracts[:10]:  # show first 10
        logger.info("  %s | %s | %.0f°F [%s] | %s | YES=%.2f",
                     c.city, c.date, c.threshold_f, c.market_type,
                     c.market_id[:12], c.yes_price)
    if len(contracts) > 10:
        logger.info("  ... and %d more", len(contracts) - 10)

    # --- Evaluate each contract against NOAA ---
    signals = []
    for c in contracts:
        if c.city not in CITY_COORDS:
            logger.warning("City %r not in CITY_COORDS — skipping %s", c.city, c.market_id)
            continue

        try:
            noaa_kwargs: dict = {
                "city": c.city,
                "date": c.date,
                "threshold": c.threshold_f,
                "city_coords": CITY_COORDS,
                "market_type": c.market_type,
                "bias_f": CITY_BIAS_F.get(c.city, 0.0),
            }
            if c.market_type in ("range", "exact"):
                noaa_kwargs["threshold_hi"] = c.threshold_hi_f
            noaa_prob = estimate_probability(**noaa_kwargs)
        except ValueError as e:
            logger.warning("NOAA lookup failed for %s: %s", c.market_id, e)
            continue

        forecast_sigma = get_forecast_sigma(c.city, c.date, CITY_COORDS)
        signal = evaluate_contract(c, noaa_prob, config, ensemble_std=forecast_sigma)
        if signal is not None:
            signals.append(signal)

    # --- Rank pre-depth signals ---
    ranked_raw = rank_signals(signals)

    if ranked_raw:
        print("\n--- Signals (before depth check) ---")
        print(format_signal_table(ranked_raw))
        print(f"\n{len(ranked_raw)} edge(s) found from {len(contracts)} contracts.")

    # --- Apply depth constraints for contracts with token IDs ---
    depth_enriched = []
    depth_filtered = 0
    for signal in signals:
        result = apply_depth_constraints(signal)
        if result is not None:
            depth_enriched.append(result)
        else:
            depth_filtered += 1

    if depth_filtered > 0:
        logger.info(
            "Depth check filtered %d/%d signals (thin books / high slippage)",
            depth_filtered, len(signals),
        )

    # --- Rank and display fillable signals ---
    ranked = rank_signals(depth_enriched)

    if ranked:
        print("\n--- Fillable signals (after depth check) ---")
        print(format_signal_table(ranked))
    elif ranked_raw:
        print("\n--- No fillable signals ---")
        print("All edges killed by thin orderbooks / high slippage.")
        print("Weather markets currently have wide spreads (bids ~$0.01, asks ~$0.99).")
        print("Consider: limit orders, simmer paper trading, or monitoring for new markets.")

    print(f"\n{len(ranked)} tradeable / {len(ranked_raw)} total signal(s) from {len(contracts)} contracts.\n")

    return ranked


def trade(config: Config, do_import: bool = False, use_clob: bool = False,
          confirmed_live: bool = False) -> None:
    """Scan for signals and execute paper/live trades."""
    if config.mode == "live" and not confirmed_live:
        logger.error(
            "MODE=live requires --confirm-live flag to execute real trades. "
            "This is a safety check to prevent accidental live trading."
        )
        sys.exit(1)

    ranked = scan(config, do_import=do_import, use_clob=use_clob)

    if not ranked:
        logger.info("No signals to trade.")
        return

    client = build_client(config)
    city_date_exposure: dict[tuple[str, str], float] = {}
    daily_exposure: dict[str, float] = {}

    for signal in ranked:
        # Per-city-date exposure cap
        key = (signal.contract.city, signal.contract.date)
        current = city_date_exposure.get(key, 0.0)
        remaining = config.max_city_date_exposure - current
        if remaining <= 0:
            logger.info("Skip %s %s — city-date cap reached ($%.0f)",
                        key[0], key[1], config.max_city_date_exposure)
            continue
        if signal.suggested_amount > remaining:
            logger.info("Cap %s %s from $%.2f to $%.2f (city-date limit)",
                        key[0], key[1], signal.suggested_amount, remaining)
            signal.suggested_amount = round(remaining, 2)

        # Daily aggregate exposure cap
        day = signal.contract.date
        day_current = daily_exposure.get(day, 0.0)
        day_remaining = config.max_daily_exposure - day_current
        if day_remaining <= 0:
            logger.info("Skip %s %s — daily cap reached ($%.0f)",
                        signal.contract.city, day, config.max_daily_exposure)
            continue
        if signal.suggested_amount > day_remaining:
            logger.info("Cap %s %s from $%.2f to $%.2f (daily limit)",
                        signal.contract.city, day, signal.suggested_amount, day_remaining)
            signal.suggested_amount = round(day_remaining, 2)

        logger.info(
            "Placing %s %s on %s (%s %.0f°F %s) — $%.2f",
            config.mode.upper(),
            signal.side.upper(),
            signal.contract.city,
            signal.contract.date,
            signal.contract.threshold_f,
            signal.contract.market_id[:12],
            signal.suggested_amount,
        )

        try:
            result = client.trade(
                market_id=signal.contract.market_id,
                side=signal.side,
                amount=signal.suggested_amount,
                source="sdk:weatherarb",
                reasoning=(
                    f"NOAA prob={signal.noaa_prob:.2f} vs market={signal.market_price:.2f} "
                    f"edge={signal.edge:+.2f} confidence={signal.confidence}"
                ),
            )
            if result.success:
                logger.info(
                    "  -> Filled %.2f shares @ %.2f (cost=$%.2f)",
                    result.shares_bought, result.new_price, result.cost,
                )
                city_date_exposure[key] = current + signal.suggested_amount
                daily_exposure[day] = day_current + signal.suggested_amount
            else:
                logger.warning("  -> Trade failed: %s", result.error or result.skip_reason)
        except Exception:
            logger.exception("  -> Trade exception for %s", signal.contract.market_id)


def backtest(config: Config, use_clob: bool = False, do_import: bool = False) -> None:
    """Full backtest cycle: scan for signals, log predictions + paper trades, resolve + score."""
    logger.info("=== BACKTEST CYCLE ===")

    # Phase 1: Scan and collect signals (reuse scan logic but capture pre-depth signals too)
    if use_clob:
        logger.info("Discovering weather contracts via CLOB API...")
        contracts = discover_clob_weather_contracts()
    else:
        client = build_client(config)
        logger.info("Discovering weather contracts via simmer (import=%s)...", do_import)
        if do_import:
            contracts = import_and_discover(client, min_volume=config.min_volume)
        else:
            contracts = discover_weather_contracts(client, min_volume=config.min_volume)

    if not contracts:
        logger.info("No weather contracts found.")
        run_backtest_cycle(resolve=True, score=True)
        return

    logger.info("Found %d weather contracts.", len(contracts))

    # Evaluate each contract against NOAA
    all_signals = []
    for c in contracts:
        if c.city not in CITY_COORDS:
            continue

        try:
            noaa_kwargs: dict = {
                "city": c.city,
                "date": c.date,
                "threshold": c.threshold_f,
                "city_coords": CITY_COORDS,
                "market_type": c.market_type,
                "bias_f": CITY_BIAS_F.get(c.city, 0.0),
            }
            if c.market_type in ("range", "exact"):
                noaa_kwargs["threshold_hi"] = c.threshold_hi_f
            noaa_prob = estimate_probability(**noaa_kwargs)
        except ValueError as e:
            logger.warning("NOAA lookup failed for %s: %s", c.market_id, e)
            continue

        # Log forecast snapshot for day-0 validation
        icao = CITY_ICAO.get(c.city)
        use_mos = icao is not None and icao.startswith("K")
        if use_mos:
            try:
                mos_data = fetch_mos_forecast(icao)
                if c.date in mos_data:
                    log_forecast_snapshot(
                        c.city, c.date, mos_data[c.date], MOS_SIGMA_F,
                        member_count=1, source="mos",
                    )
            except RuntimeError as e:
                logger.warning("MOS snapshot failed for %s: %s", c.city, e)
        else:
            forecasts = get_forecast(c.city, CITY_COORDS)
            for day in forecasts:
                if day["date"] == c.date:
                    log_forecast_snapshot(
                        c.city, c.date, day["mean"], day["std"],
                        len(day["members"]), source="ensemble",
                    )
                    break

        forecast_sigma = get_forecast_sigma(c.city, c.date, CITY_COORDS)
        signal = evaluate_contract(c, noaa_prob, config, ensemble_std=forecast_sigma)
        if signal is not None:
            all_signals.append(signal)

    # Apply depth constraints
    ranked = []
    for signal in all_signals:
        result = apply_depth_constraints(signal)
        if result is not None:
            ranked.append(result)

    ranked = rank_signals(ranked)

    # Display
    if ranked:
        print("\n--- Fillable signals (backtest logging) ---")
        print(format_signal_table(ranked))
    print(f"\n{len(ranked)} tradeable / {len(all_signals)} total signal(s) from {len(contracts)} contracts.\n")

    # Phase 2: Log predictions + paper trades
    run_backtest_scan(all_signals, ranked, max_city_date_exposure=config.max_city_date_exposure, max_daily_exposure=config.max_daily_exposure)

    # Phase 3: Resolve + score
    run_backtest_cycle(resolve=True, score=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="WeatherArb — weather contract arbitrage")
    parser.add_argument("--trade", action="store_true", help="Execute trades on signals")
    parser.add_argument("--import", dest="do_import", action="store_true",
                        help="Import external weather markets before scanning")
    parser.add_argument("--clob", action="store_true",
                        help="Discover markets directly from Polymarket CLOB API (includes intl)")
    parser.add_argument("--confirm-live", action="store_true",
                        help="Required safety flag when MODE=live to confirm real trading")
    parser.add_argument("--backtest", action="store_true",
                        help="Full backtest cycle: scan + log predictions/trades + resolve + score")
    parser.add_argument("--resolve", action="store_true",
                        help="Resolve past outcomes only (fetch actuals via METAR/Open-Meteo)")
    parser.add_argument("--refresh-temps", action="store_true",
                        help="Re-fetch actual temps for all outcomes using METAR (fixes grid mismatch)")
    parser.add_argument("--score", action="store_true",
                        help="Score existing predictions/trades against resolved outcomes")
    args = parser.parse_args()

    try:
        config = Config.from_env()
    except ValueError as e:
        logger.error("Config error: %s", e)
        sys.exit(1)

    logger.info("WeatherArb starting — mode=%s venue=%s bankroll=$%.0f",
                config.mode, config.venue, config.bankroll)

    # --- Refresh temps with METAR ---
    if args.refresh_temps:
        print("\n  Refreshing outcome temps with METAR station data...")
        n = refresh_outcome_temps()
        print(f"  {n} outcomes updated with METAR temps.")
        return

    # --- Standalone resolve/score (no scan needed) ---
    if args.resolve and not args.backtest:
        run_backtest_cycle(resolve=True, score=False)
        return

    if args.score and not args.backtest:
        run_backtest_cycle(resolve=False, score=True)
        return

    # --- Backtest: scan + log + resolve + score ---
    if args.backtest:
        backtest(config, use_clob=args.clob, do_import=args.do_import)
        return

    # --- Normal scan or trade ---
    if args.trade:
        trade(config, do_import=args.do_import, use_clob=args.clob,
              confirmed_live=args.confirm_live)
    else:
        scan(config, do_import=args.do_import, use_clob=args.clob)


if __name__ == "__main__":
    main()
