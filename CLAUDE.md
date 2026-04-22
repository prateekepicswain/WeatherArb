# WeatherArb

Weather arbitrage bot. Compares NOAA ensemble forecasts against Polymarket weather contract prices, identifies mispricings, validates orderbook depth.

## Status (2026-04-22)

**Model v6 deployed.** Calibration regression on 117 trades revealed exact-bin model overconfidence (actual hit rate ~30% vs model's 2-10%). v6 applies a principled probability floor and re-enables international exact bins.

v5 cumulative baseline (117 resolved trades): 70W/47L (60% WR), P&L +$59.71. Core NO exact+range: -$21.44 on 99 trades. Exceedance arm: +$88.67 on 4 trades (the real alpha). Kendall τ(edge, won) = −0.146 (edge negatively correlated with winning → inflated by model overconfidence).

v6 fixes (2026-04-22):
1. **EXACT_PROB_FLOOR = 0.12** — Floors `model_prob` for exact bins before edge calculation. Calibration showed actual hit rate ~30% across all model_prob < 0.15 buckets; floor prevents inflated edge on near-zero probability assignments. `config.EXACT_PROB_FLOOR`.
2. **$10 sizing for high-edge exact** — When computed edge > 0.25 on exact bins, position capped at $10 (vs flat $15). Regression showed 41% WR on edge > 0.25 exact — worst performing segment.
3. **Re-enable intl exact bins** — Reverted `BLOCK_INTL_EXACT=True` (v5) to `False`. With METAR resolution at ~3% mismatch, the original 58% reason is gone. Prob floor provides a principled filter instead of an outright ban.
4. **model_prob_adj logging** — `paper_trades.jsonl` now records `model_prob_adj` (the floored value) when different from raw `model_prob`, for calibration tracking.
5. **MODEL_VERSION = "v6"** — Use `python analyse.py --model-version v6` to isolate v6 forward evaluation.

v6 kill criteria (evaluated over first 40 resolved v6 NO-side trades):
- **Halt exact trading** if NO-side exact WR < 60%
- **Full pause** if cumulative P&L < −$100
- **Immediate pause** if rolling 10-trade WR < 35% at any point
- **Declare v6 working** if 60+ resolved trades with WR ≥ 65% and P&L positive

Previous fixes (v3-v5, still active):
- IEM METAR for resolution (mismatch 58%→3%), fixed ICAO codes (Paris: LFPB, London: EGLC), flat $15 base sizing, NO-only trading, per-city-date $50 cap, per-city bias corrections, notional exposure cap (5x), empirical sigma floor, dedup, fee accounting (2%), $200 daily exposure cap.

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

## Next Steps (as of 2026-04-22)
1. **Monitor v6 kill criteria** — watch first 40 resolved v6 NO-side trades. Use `python analyse.py --model-version v6` daily. Halt triggers: exact WR < 60%, P&L < -$100, rolling 10-WR < 35%.
2. **Update per-city bias with METAR** — `CITY_BIAS_F` should be recomputed using METAR actuals (not Open-Meteo archive). Run `--refresh-temps` first. International cities (Singapore, Chengdu, Beijing) show 2-6°F bias.
3. **Kalshi integration** — API researched, 5 US cities, RSA-PSS auth, `kalshi-python-sync` SDK. Needs `kalshi_client.py`.
4. **Test suite** — unit tests for METAR fetch, probability functions, strategy evaluation.
5. **Go live** — only after Brier < 0.25 and positive P&L over 200+ independent city-dates with v6.
