# WeatherArb

Weather arbitrage bot. Compares NOAA ensemble forecasts against Polymarket weather contract prices, identifies mispricings, sizes via Kelly criterion, validates orderbook depth.

## Status (2026-04-20)

**Model v3 deployed.** Major fixes based on v2 backtest analysis (36 trades, April 16-17):

v2 results: Brier 0.12 (good), but P&L was -$7.24 excluding one lucky Karachi trade (+$337).
Root causes identified: overconfident sigma, YES-side loss machine, duplicate trade logging, no fee accounting.

v3 fixes:
1. **Empirical error floor** — `compute_range_prob_smoothed` sigma floored at 2.5°F (was using ensemble std ~0.8°F, true forecast error ~3°F). Prevents overconfident narrow-bin predictions.
2. **Per-city bias corrections** — `CITY_BIAS_F` dict in config.py. NYC -3.0°F, LA -3.2°F, Karachi +2.4°F, etc. Damped 50% from observed errors.
3. **Block YES-exact trades** — exact bins (~1.8°F) too narrow for model MAE. Only NO-side exact trades allowed.
4. **YES-side edge premium** — YES trades require min_edge + 0.10 extra. Falls back to NO if available.
5. **Removed ensemble spread discount** — data showed low-std cities had biggest errors (backwards).
6. **Notional exposure cap** — max 5x notional/position ratio to prevent penny-contract leverage.
7. **Dedup fix** — `run_backtest_scan` now deduplicates by (market_id, target_date). Existing data cleaned.
8. **Fee accounting** — 2% Polymarket taker fee included in P&L scoring.
9. **Enhanced scoring** — per-side/type breakdowns, model-vs-market Brier, P&L excl best trade, consistency ratio.
10. **Cron fixed** — absolute python path (was `source .venv/bin/activate` which fails in cron's /bin/sh).

**Next step:** Accumulate v3 data for 15-20 days (target 200+ unique city-date observations). Go-live criteria: model Brier < market Brier, P&L positive excl best trade, NO-side win rate > 70%.

---

## Architecture

```
main.py        — CLI: --clob / --import / --trade / --confirm-live / --backtest / --resolve / --score
config.py      — Config from env, 34 city coords (12 US + 22 intl), A/B/C tier classification
noaa.py        — Open-Meteo GFS ensemble (31 members), exceedance/range/exact probability, configurable bias
scanner.py     — Dual discovery: simmer-sdk OR direct CLOB API, regex parsing, 57 city aliases, token IDs
strategy.py    — Edge detection, Kelly sizing (via simmer_sdk.sizing), depth-aware capping
depth.py       — CLOB orderbook depth, 75% vol constraint, 50% slippage guard, 30s cache
backtest.py    — Forward backtesting: JSONL logging, Open-Meteo Archive resolution, Brier scoring
state/         — JSONL logs: forecast_snapshots, predictions, paper_trades, outcomes
```

## NOAA Pipeline
- **Source:** Open-Meteo GFS ensemble — 31 members, free, no key
- **Probability modes:** exceedance P(T>=X), range P(X<=T<Y), exact P(X-0.5<=T<X+0.5)
- **Bias correction:** Configurable via `WARM_BIAS_F` env var (default 0.0, was 2.0 — found to be destructive)
- **Range/exact smoothing:** Gaussian CDF integration (replaces discrete 1/31 counting)
- **Ensemble spread discount:** Positions scaled down when ensemble std > 2F (agreement factor 0.3-1.0)
- **Horizon:** Day 1-2 reliable (MAE ~3.6F). Day 3+ unreliable. Capped by `MAX_FORECAST_DAYS`.
- **Caching:** 5 min per city. Ensemble cached in-memory by (lat, lon).

## Market Discovery

**Path 1: simmer-sdk** (`python main.py` or `--import`) — `find_markets()` + `list_importable_markets()` with 14 queries. Token IDs via Gamma API (broken for weather markets).

**Path 2: Direct CLOB** (`python main.py --clob`) **<-- preferred** — Paginates `clob.polymarket.com/sampling-markets`, filters by "temperature" + active. Token IDs from response directly. Finds exceedance, range, and exact markets.

## Depth Pipeline
- `GET clob.polymarket.com/book?token_id={id}` — public, no auth
- Position cap: `min(kelly_amount, 75% of book depth within price limit)`
- Slippage guard: rejects if slippage > 50% of edge
- Confidence: high (edge>=0.25 + tier A/B), medium (edge>=0.15), low (dropped)

## Forward Backtesting (backtest.py)
- **Logging:** 4 JSONL files in `state/` — forecast_snapshots, predictions, paper_trades, outcomes
- **Resolution:** Open-Meteo Archive API (`archive-api.open-meteo.com/v1/archive`) — actual daily max temp, ~24h lag
- **Scoring:** Brier score (trade-level + model-level), win rate, P&L, calibration bins (10% buckets)
- **Goal:** Brier < 0.25, positive P&L over 50+ trades before going live

---

## Running

```bash
source .venv/bin/activate
python main.py --clob                   # Scan via CLOB (preferred)
python main.py                           # Scan via simmer-sdk
python main.py --import                  # Import external markets, then scan
python main.py --trade --clob            # Paper trade
python main.py --trade --confirm-live    # Live trade (requires MODE=live)
python main.py --backtest --clob         # Full cycle: scan + log + resolve + score
python main.py --resolve                 # Resolve past outcomes only
python main.py --score                   # Score existing logs only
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
| `KELLY_MULTIPLIER` | 0.25 | fractional Kelly (25%) |
| `MAX_POSITION_FRACTION` | 0.05 | max 5% bankroll per trade |
| `MAX_FORECAST_DAYS` | 2 | day 1-2 only |
| `DAILY_LOSS_LIMIT` | 0.15 | **not yet enforced** |
| `BANKROLL` | 500 | |
| `WARM_BIAS_F` | 0.0 | ensemble bias correction (°F subtracted) |
| `MIN_MARKET_PRICE` | 0.08 | skip contracts priced below this |

## Security
- Secrets redacted in `Config.__repr__`; numeric bounds validated in `__post_init__`
- Live trading double-gated: `MODE=live` env + `--confirm-live` CLI flag
- See `.gitignore` for excluded files

## Dependencies
- **simmer-sdk** 0.9.23, **httpx**, **python-dotenv** — Python 3.14, venv at `.venv/`

## Known Issues
- `daily_loss_limit` config exists but not enforced (no state tracking)
- Gamma API doesn't index weather markets — use `--clob` path instead
- Resolution source mismatch: NOAA grid points vs Open-Meteo Archive (both grid-based, but interpolation may differ)
- No test suite yet
- Per-city bias corrections seeded from only 16 city-days (n=1 per city). Update `CITY_BIAS_F` once n >= 20 per city.
- NO-side win rate may be partially base rate (narrow bins are unlikely regardless of model). Need model-vs-market Brier comparison to confirm alpha.
- Correlated trades: multiple bins on same city-date inflate effective trade count. True independent N ≈ unique city-dates, not total trades.

## Next Steps (as of 2026-04-20)
1. **Accumulate v3 data** — cron running 10AM/6PM daily. Target 200+ unique city-date observations (~15 days).
2. **Score v3 separately** — trades logged with `model_version: "v3"`. Compare v3 P&L and Brier against v2 baseline.
3. **Update per-city bias** — refresh `CITY_BIAS_F` once each city has n >= 10 observations. Consider seasonal adjustments.
4. **Enforce daily loss limit** — add state tracking to cap losses at 15% of bankroll per day.
5. **Enforce daily loss limit** — `daily_loss_limit=0.15` exists in config but no state tracking.
6. **Test suite** — unit tests for noaa probability functions, strategy edge calculation, backtest scoring.
7. **Go live** — only after Brier < 0.25 and positive P&L over 50+ paper trades.
