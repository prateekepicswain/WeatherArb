# WeatherArb

Weather arbitrage bot. Compares NOAA ensemble forecasts against Polymarket weather contract prices, identifies mispricings, validates orderbook depth.

## Status (2026-04-21)

**Model v5 deployed.** Major data source fix + strategy recalibration based on Citadel quant analysis:

v4 honest results (after METAR fix): 31W/28L, P&L +$44.22. Previous +$81.55 included ~$37 of resolution luck from Open-Meteo grid vs WU station mismatch.

v5 fixes:
1. **IEM METAR for resolution** — Replaced Open-Meteo Archive (grid-interpolated) with IEM ASOS/METAR station data for `actual_high_f` in outcomes. Same underlying source as Weather Underground (Polymarket's oracle). **Mismatch dropped 58% → 11%.**
2. **Fixed ICAO station codes** — Paris: LFPG→LFPB (Le Bourget), London: EGLL→EGLC (City Airport). These were wrong stations, causing systematic bias.
3. **Flat sizing** — Replaced Kelly (which amplified miscalibrated edges) with flat $15/trade. `config.use_flat_sizing=True`.
4. **Block international exact bins** — 58% mismatch on ~1.8°F bins is structural (grid vs station). `config.block_intl_exact=True`. US exact bins (MOS-based) still allowed.
5. **Daily aggregate exposure cap** — `config.max_daily_exposure=$200`. Limits total capital per target date.

Previous fixes (v3-v4, still active):
- NO-only trading, per-city-date $50 cap, per-city bias corrections, notional exposure cap (5x), empirical sigma floor, dedup, fee accounting (2%), enhanced scoring.

**Next step:** Accumulate v5 data for 15-20 days. The remaining 6/57 (11%) disagreements are bin-boundary edge cases — acceptable.

---

## Architecture

```
main.py        — CLI: --clob / --trade / --backtest / --resolve / --refresh-temps / --score
config.py      — Config from env, 34 city coords, ICAO codes, timezones, A/B/C tiers, bias corrections
noaa.py        — IEM MOS (US), Open-Meteo GFS ensemble (intl), IEM METAR station observations
scanner.py     — Dual discovery: simmer-sdk OR direct CLOB API, regex parsing, 57 city aliases
strategy.py    — Edge detection, flat sizing (or Kelly), depth-aware capping, intl exact blocking
depth.py       — CLOB orderbook depth, 75% vol constraint, 50% slippage guard, 30s cache
backtest.py    — JSONL logging, METAR/Open-Meteo resolution, Polymarket ground truth, Brier scoring
analyse.py     — Granular P&L: daily breakdown, robustness, resolution mismatch, naive NO baseline
state/         — JSONL logs: forecast_snapshots, predictions, paper_trades, outcomes
```

## Forecast Pipeline
- **US cities:** IEM MOS (GFS Model Output Statistics) — point forecast at airport station, calibrated sigma=2.0°F
- **International cities:** Open-Meteo GFS ensemble — 31 members, Gaussian CDF, sigma floor=5.0°F
- **Resolution verification:** IEM METAR station observations (same source as Weather Underground)
- **Bias correction:** Per-city `CITY_BIAS_F` dict (international only, seeded from April 14-20)
- **Horizon:** Day 1-2 only. Capped by `MAX_FORECAST_DAYS=2`.
- **Caching:** 5 min forecast, 1 hour METAR observations. 1s throttle between IEM requests.

## Market Discovery

**Path 1: simmer-sdk** (`python main.py` or `--import`) — `find_markets()` + `list_importable_markets()`.

**Path 2: Direct CLOB** (`python main.py --clob`) **<-- preferred** — Paginates `clob.polymarket.com/sampling-markets`, filters by "temperature" + active. Finds exceedance, range, and exact markets.

## Depth Pipeline
- `GET clob.polymarket.com/book?token_id={id}` — public, no auth
- Position cap: `min(flat_size, 75% of book depth within price limit)`
- Slippage guard: rejects if slippage > 50% of edge
- Confidence: high (edge>=0.25 + tier A/B), medium (edge>=0.15), low (dropped)

## Forward Backtesting (backtest.py)
- **Logging:** 4 JSONL files in `state/`
- **Resolution:** Polymarket CLOB API (ground truth: winner). IEM METAR for actual temps (bias tracking).
- **Scoring:** Brier score (trade + model level), win rate, P&L, calibration bins
- **Goal:** Brier < 0.25, positive P&L over 200+ independent city-dates

---

## Running

```bash
source .venv/bin/activate
python main.py --clob                   # Scan via CLOB (preferred)
python main.py --trade --clob            # Paper trade
python main.py --trade --confirm-live    # Live trade (requires MODE=live)
python main.py --backtest --clob         # Full cycle: scan + log + resolve + score
python main.py --resolve                 # Resolve past outcomes only
python main.py --refresh-temps           # Re-fetch actual temps with METAR (fixes grid mismatch)
python main.py --score                   # Score existing logs only
python analyse.py                        # Granular P&L analysis
python analyse.py --date 2026-04-20      # Single day analysis
```

## Config

Env vars from `.env` (gitignored). Template: `.env.template`.

| Variable | Default | Notes |
|---|---|---|
| `SIMMER_API_KEY` | required | simmer.markets/dashboard |
| `WALLET_PRIVATE_KEY` | "" | live Polymarket trading |
| `VENUE` | sim | sim / polymarket / kalshi |
| `MODE` | paper | paper / live |
| `MIN_EDGE` | 0.15 | minimum edge to signal |
| `MIN_VOLUME` | 10000 | minimum market volume (USD) |
| `MAX_FORECAST_DAYS` | 2 | day 1-2 only |
| `BANKROLL` | 500 | |
| `MIN_MARKET_PRICE` | 0.08 | skip contracts priced below this |
| `BLOCK_YES_SIDE` | true | block all YES-side trades |
| `USE_FLAT_SIZING` | true | flat $N per trade instead of Kelly |
| `FLAT_SIZE_USD` | 15.0 | flat position size |
| `BLOCK_INTL_EXACT` | true | block exact bins for international cities |
| `MAX_CITY_DATE_EXPOSURE` | 50 | max USD per city-date pair |
| `MAX_DAILY_EXPOSURE` | 200 | max total USD per target date |
| `KELLY_MULTIPLIER` | 0.25 | fractional Kelly (only if USE_FLAT_SIZING=false) |
| `MAX_POSITION_FRACTION` | 0.05 | max 5% bankroll per trade |
| `DAILY_LOSS_LIMIT` | 0.15 | **not yet enforced** |
| `WARM_BIAS_F` | 0.0 | global ensemble bias (°F subtracted) |

## Security
- Secrets redacted in `Config.__repr__`; numeric bounds validated in `__post_init__`
- Live trading double-gated: `MODE=live` env + `--confirm-live` CLI flag
- See `.gitignore` for excluded files

## Dependencies
- **simmer-sdk** 0.9.23, **httpx**, **python-dotenv** — Python 3.14, venv at `.venv/`

## Known Issues
- `daily_loss_limit` config exists but not enforced (no state tracking)
- Gamma API doesn't index weather markets — use `--clob` path instead
- Resolution mismatch down to 11% (6/57 trades) — remaining are bin-boundary edge cases (temp exactly on threshold)
- Hong Kong ICAO (VHHH) may be wrong — Polymarket might use HKO King's Park. Needs per-contract verification.
- Karachi ICAO (OPKC) may be wrong — Polymarket might use OPMR Masroor Airbase.
- Per-city bias corrections seeded from only 16 city-days (n=1 per city). Update once n >= 10 per city.
- Model Brier (0.2817) < market Brier (0.3021), delta +0.0203. Suggestive but n=59 is not statistically significant.
- True independent N = 29 unique city-dates, not 59 trades.
- Robinhood has NO API for prediction markets (app-only, Kalshi-powered underneath).

## Next Steps (as of 2026-04-21)
1. **Accumulate v5 data** — cron running 10AM/6PM daily. Target 200+ unique city-date observations.
2. **Update per-city bias with METAR** — `CITY_BIAS_F` should be recomputed using METAR actuals (not Open-Meteo archive). Run `--refresh-temps` first.
3. **Kalshi integration** — API researched, 5 US cities, RSA-PSS auth, `kalshi-python-sync` SDK. Needs `kalshi_client.py`.
4. **Test suite** — unit tests for METAR fetch, probability functions, strategy evaluation.
5. **Go live** — only after Brier < 0.25 and positive P&L over 200+ independent city-dates.
