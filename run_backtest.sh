#!/bin/bash
cd /Users/swadesh/coding/WeatherArb
.venv/bin/python3 main.py --backtest --clob >> state/cron.log 2>&1
echo "--- $(date) ---" >> state/cron.log
