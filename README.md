# WeatherArb

Weather contract arbitrage bot. Compares GFS/MOS forecasts against Polymarket weather contract prices, identifies mispricings, and paper-trades with position sizing and orderbook depth checks.

**Status:** Model v6 — paper trading, accumulating data toward 200+ independent city-date observations before going live.

---

## How It Works

1. **Forecast** — Fetches GFS Model Output Statistics (IEM MOS) for US cities and Open-Meteo GFS ensemble for international cities. Produces a probability distribution over daily high temperatures at airport stations.
2. **Market discovery** — Paginates the Polymarket CLOB API for active temperature contracts (exceedance, range, exact bins).
3. **Edge calculation** — Compares model probability to market NO price. Edge = `(1 − model_prob) − no_price`. Minimum edge 0.15 to signal.
4. **Depth check** — Fetches the CLOB orderbook, caps position at 75% of book depth, rejects if slippage > 50% of edge.
5. **Logging** — Paper trades, predictions, and outcomes stored as JSONL in `state/`.
6. **Resolution** — Resolves past trades via Polymarket ground truth and IEM METAR station observations (same source as Weather Underground / Polymarket's oracle).

---

## Quick Start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.template .env   # fill in SIMMER_API_KEY

python main.py --clob                   # scan markets
python main.py --backtest --clob        # full cycle: scan + log + resolve + score
python main.py --resolve                # resolve past outcomes only
python main.py --score                  # score existing logs only
python analyse.py                       # granular P&L report
python analyse.py --since 2026-04-22   # filter by date
python analyse.py --model-version v6   # isolate v6 forward evaluation
```

---

## Architecture

| File | Role |
|---|---|
| `main.py` | CLI entry point: `--clob / --trade / --backtest / --resolve / --score` |
| `config.py` | City coordinates, ICAO codes, tiers, bias corrections, Config dataclass |
| `noaa.py` | IEM MOS (US), Open-Meteo GFS ensemble (intl), IEM METAR observations |
| `scanner.py` | Market discovery via Polymarket CLOB API, contract parsing |
| `strategy.py` | Edge detection, prob floor, flat sizing, depth-aware position cap |
| `depth.py` | CLOB orderbook depth, VWAP fill, slippage guard |
| `backtest.py` | JSONL logging, outcome resolution, Brier scoring |
| `analyse.py` | Granular P&L: daily breakdown, robustness, calibration, range deep-dive |
| `state/` | JSONL logs: `paper_trades`, `predictions`, `outcomes`, `forecast_snapshots` |

---

## Key Config

| Variable | Default | Notes |
|---|---|---|
| `SIMMER_API_KEY` | required | simmer.markets/dashboard |
| `MODE` | `paper` | `paper` or `live` |
| `VENUE` | `sim` | `sim`, `polymarket`, or `kalshi` |
| `MIN_EDGE` | `0.15` | minimum edge to signal |
| `FLAT_SIZE_USD` | `15.0` | base position size per trade |
| `BLOCK_YES_SIDE` | `true` | YES-side blocked (2W/12L all-time) |
| `BLOCK_INTL_EXACT` | `false` | intl exact bins enabled (v6) |
| `MAX_CITY_DATE_EXPOSURE` | `50` | max USD per city-date pair |
| `MAX_DAILY_EXPOSURE` | `200` | max total USD per target date |

Full config reference and architecture notes: see `CLAUDE.md`.
