# WeatherArb

Weather arbitrage bot. Compares NOAA ensemble forecasts against Polymarket weather contract prices, identifies mispricings, sizes via Kelly criterion, validates orderbook depth.

## Status (2026-04-16)

Pipeline working end-to-end. Backtest CLI wired up and first forward test cycle logged.
First run: 19 signals from 69 contracts, edges 15-71 cents. State logging active.

**Next step:** Run `python main.py --backtest --clob` daily for 7+ days. After 2+ days, run `--resolve` and `--score` to check actuals.

---

## Architecture

```
main.py        — CLI: --clob / --import / --trade / --confirm-live / --backtest / --resolve / --score
config.py      — Config from env, 34 city coords (12 US + 22 intl), A/B/C tier classification
noaa.py        — Open-Meteo GFS ensemble (31 members), exceedance/range/exact probability, 2F warm bias
scanner.py     — Dual discovery: simmer-sdk OR direct CLOB API, regex parsing, 57 city aliases, token IDs
strategy.py    — Edge detection, Kelly sizing (via simmer_sdk.sizing), depth-aware capping
depth.py       — CLOB orderbook depth, 75% vol constraint, 50% slippage guard, 30s cache
backtest.py    — Forward backtesting: JSONL logging, Open-Meteo Archive resolution, Brier scoring
state/         — JSONL logs: forecast_snapshots, predictions, paper_trades, outcomes
```

## NOAA Pipeline
- **Source:** Open-Meteo GFS ensemble — 31 members, free, no key
- **Probability modes:** exceedance P(T>=X), range P(X<=T<Y), exact P(X-0.5<=T<X+0.5)
- **Warm bias:** 2F subtracted before comparison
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

## Security
- Secrets redacted in `Config.__repr__`; numeric bounds validated in `__post_init__`
- Live trading double-gated: `MODE=live` env + `--confirm-live` CLI flag
- See `.gitignore` for excluded files

## Dependencies
- **simmer-sdk** 0.9.23, **httpx**, **python-dotenv** — Python 3.14, venv at `.venv/`

## Known Issues
- `daily_loss_limit` config exists but not enforced (no state tracking)
- Gamma API doesn't index weather markets — use `--clob` path instead
- GFS ensemble: 31 members -> noisy for narrow ranges (exact/range markets)
- GFS warm bias 2F applied globally — may be inaccurate for tropical/Asian cities
- Resolution source mismatch: NOAA grid points vs Wunderground weather stations (unquantified)
- No test suite yet
- `--backtest`/`--resolve`/`--score` CLI flags wired and working (2026-04-16)
