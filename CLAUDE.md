# WeatherArb

Weather arbitrage bot. Compares NOAA ensemble forecasts against Polymarket weather contract prices, identifies mispricings, sizes via Kelly criterion, validates orderbook depth.

## Status (2026-04-16)

Model calibration v2 deployed. Six fixes: removed destructive 2F bias, Gaussian smoothing for range/exact,
min price floor ($0.08), ensemble spread discount, forecast snapshot logging, Brier scoring bug fix.
First backtest Brier was 0.40 (worse than random). Post-fix signals are all >= $0.08, fewer but higher quality.

**Next step:** Accumulate 3-5 days of data with v2 model, resolve + score to validate improvement. Cron running at 10AM/6PM.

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
- GFS ensemble: 31 members -> now Gaussian-smoothed for range/exact (was noisy with discrete counting)
- GFS bias: default 0.0 now (was 2F, found destructive). Per-city corrections TBD after more data
- Resolution source mismatch: NOAA grid points vs Wunderground weather stations (unquantified)
- No test suite yet
- `--backtest`/`--resolve`/`--score` CLI flags wired and working (2026-04-16)
- Austin missing from CITY_COORDS (4 contracts skipped)
- Calibration mid-range (20-70%) has poor sample size — need more data

## Next Steps (as of 2026-04-16)
1. **Accumulate v2 data** — cron running 10AM/6PM daily. Need 3-5 days before meaningful scoring.
2. **Resolve + score** — after 2026-04-17, run `--resolve --score` to check v2 Brier vs v1's 0.40.
3. **Per-city bias corrections** — v2 day-0 shows MAE=2.9F, Bias=-0.6F (slight cool). Tier B cities have -2.0F bias (model runs cold for London/Paris/Seoul/Toronto). Fit per-tier or per-city corrections once n >= 20 per city.
4. **Add Austin** to CITY_COORDS (30.2672, -97.7431) — 4 contracts currently skipped.
5. **Enforce daily loss limit** — `daily_loss_limit=0.15` exists in config but no state tracking.
6. **Test suite** — unit tests for noaa probability functions, strategy edge calculation, backtest scoring.
7. **Go live** — only after Brier < 0.25 and positive P&L over 50+ paper trades.
