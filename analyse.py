"""Granular P&L analysis for WeatherArb paper trades.

Reads state/paper_trades.jsonl and state/outcomes.jsonl, produces
daily breakdowns, robustness checks, and strategy insights.

Usage:
    python analyse.py                         # full report
    python analyse.py --date 2026-04-20       # single target date
    python analyse.py --since 2026-04-21      # since date (inclusive)
    python analyse.py --since 2026-04-19 --until 2026-04-21  # date range
"""

from __future__ import annotations

import argparse
import statistics
from collections import defaultdict
from datetime import datetime, timezone

from backtest import PAPER_TRADES, OUTCOMES, TAKER_FEE, _load_jsonl, _check_trade_won, _check_outcome
from config import CITY_TIERS

# Bin width for exact markets (~1.8°F per Polymarket)
EXACT_BIN_WIDTH_F = 1.8


def _compute_pnl(trade: dict, won: bool) -> tuple[float, float]:
    """Return (gross_pnl, net_pnl) for a resolved trade."""
    fill_price = trade.get("effective_price", trade["market_price"])
    position_usd = trade["position_usd"]
    if fill_price <= 0:
        return 0.0, 0.0
    shares = position_usd / fill_price
    fee = position_usd * TAKER_FEE
    if won:
        gross = shares * (1.0 - fill_price)
        return gross, gross - fee
    else:
        return -position_usd, -position_usd - fee


def _resolve_trades(
    trades: list[dict],
    outcomes_by_market: dict[str, dict],
    outcomes_by_key: dict[tuple[str, str], dict],
) -> list[dict]:
    """Join trades with outcomes, compute P&L for each resolved trade.

    Each resolved trade gets a 'resolution_source' field:
      - "polymarket": ground truth from Polymarket CLOB API
      - "inferred": derived from actual_high_f temperature (unreliable)
    """
    resolved = []
    for t in trades:
        won = _check_trade_won(t, outcomes_by_market)
        source = "polymarket"
        if won is None:
            key = (t["city"], t["target_date"])
            outcome = outcomes_by_key.get(key)
            if outcome and outcome.get("actual_high_f") is not None:
                won = _check_outcome(
                    outcome["actual_high_f"],
                    t["market_type"],
                    t["threshold_f"],
                    t["threshold_hi_f"],
                    t["side"],
                )
                source = "inferred"
        if won is None:
            continue
        gross, net = _compute_pnl(t, won)
        # Propagate actual temp observation for calibration / range analysis
        actual_high_f = None
        if t.get("market_id") and t["market_id"] in outcomes_by_market:
            actual_high_f = outcomes_by_market[t["market_id"]].get("actual_high_f")
        if actual_high_f is None:
            oc = outcomes_by_key.get((t["city"], t["target_date"]))
            if oc:
                actual_high_f = oc.get("actual_high_f")

        resolved.append({
            **t,
            "won": won,
            "gross_pnl": round(gross, 2),
            "net_pnl": round(net, 2),
            "resolution_source": source,
            "actual_high_f": actual_high_f,
        })
    return resolved


def _print_divider(char: str = "=", width: int = 100) -> None:
    print(char * width)


def _print_header(title: str) -> None:
    print()
    _print_divider()
    print(f"  {title}")
    _print_divider()


def section_daily_summary(resolved: list[dict]) -> None:
    _print_header("DAILY P&L SUMMARY")

    by_date: dict[str, list[dict]] = defaultdict(list)
    for t in resolved:
        by_date[t["target_date"]].append(t)

    fmt = "  {:<12s} {:>6s} {:>5s} {:>6s} {:>10s} {:>10s} {:>10s} {:>7s} {:>10s} {:>10s}"
    print(fmt.format("Date", "Trades", "Wins", "Losses", "Capital", "Gross", "Net P&L", "ROI%", "Best", "Worst"))
    print("  " + "-" * 96)

    total_trades = total_wins = total_losses = 0
    total_capital = total_gross = total_net = 0.0
    all_pnls: list[float] = []

    for date_str in sorted(by_date):
        trades_day = by_date[date_str]
        wins = sum(1 for t in trades_day if t["won"])
        losses = len(trades_day) - wins
        capital = sum(t["position_usd"] for t in trades_day)
        gross = sum(t["gross_pnl"] for t in trades_day)
        net = sum(t["net_pnl"] for t in trades_day)
        pnls = [t["net_pnl"] for t in trades_day]
        best = max(pnls)
        worst = min(pnls)
        roi = net / capital * 100 if capital > 0 else 0

        total_trades += len(trades_day)
        total_wins += wins
        total_losses += losses
        total_capital += capital
        total_gross += gross
        total_net += net
        all_pnls.extend(pnls)

        short_date = date_str[5:]  # "04-20"
        print(fmt.format(
            short_date, str(len(trades_day)), str(wins), str(losses),
            f"${capital:.0f}", f"${gross:+.2f}", f"${net:+.2f}",
            f"{roi:+.1f}%", f"${best:+.2f}", f"${worst:+.2f}",
        ))

    print("  " + "-" * 96)
    total_roi = total_net / total_capital * 100 if total_capital > 0 else 0
    print(fmt.format(
        "TOTAL", str(total_trades), str(total_wins), str(total_losses),
        f"${total_capital:.0f}", f"${total_gross:+.2f}", f"${total_net:+.2f}",
        f"{total_roi:+.1f}%",
        f"${max(all_pnls):+.2f}" if all_pnls else "—",
        f"${min(all_pnls):+.2f}" if all_pnls else "—",
    ))

    if all_pnls:
        avg = statistics.mean(all_pnls)
        med = statistics.median(all_pnls)
        std = statistics.stdev(all_pnls) if len(all_pnls) >= 2 else 0
        print(f"\n  Avg trade P&L: ${avg:+.2f}  |  Median: ${med:+.2f}  |  Std: ${std:.2f}")
        if std > 0:
            print(f"  Sharpe-like ratio (avg/std): {avg/std:.3f}")


def section_robustness(resolved: list[dict]) -> None:
    _print_header("ROBUSTNESS — P&L EXCLUDING TOP TRADES")

    by_date: dict[str, list[dict]] = defaultdict(list)
    for t in resolved:
        by_date[t["target_date"]].append(t)

    fmt = "  {:<12s} {:>10s} {:>10s} {:>10s} {:>10s} {:>12s}"
    print(fmt.format("Date", "Full P&L", "-Top1", "-Top2", "-Top3", "Median Trade"))
    print("  " + "-" * 68)

    all_pnls: list[float] = []

    for date_str in sorted(by_date):
        pnls = sorted([t["net_pnl"] for t in by_date[date_str]], reverse=True)
        full = sum(pnls)
        minus1 = sum(pnls[1:]) if len(pnls) > 1 else 0
        minus2 = sum(pnls[2:]) if len(pnls) > 2 else 0
        minus3 = sum(pnls[3:]) if len(pnls) > 3 else 0
        med = statistics.median(pnls)
        all_pnls.extend(pnls)

        short_date = date_str[5:]
        print(fmt.format(
            short_date,
            f"${full:+.2f}", f"${minus1:+.2f}", f"${minus2:+.2f}", f"${minus3:+.2f}",
            f"${med:+.2f}",
        ))

    if all_pnls:
        all_sorted = sorted(all_pnls, reverse=True)
        full = sum(all_sorted)
        print("  " + "-" * 68)
        print(fmt.format(
            "TOTAL",
            f"${full:+.2f}",
            f"${sum(all_sorted[1:]):+.2f}",
            f"${sum(all_sorted[2:]):+.2f}",
            f"${sum(all_sorted[3:]):+.2f}",
            f"${statistics.median(all_sorted):+.2f}",
        ))

        profitable_without_top = sum(all_sorted[1:])
        if profitable_without_top > 0:
            print(f"\n  Edge survives removing best trade: ${profitable_without_top:+.2f}")
        else:
            print(f"\n  WARNING: P&L goes negative removing best trade (${profitable_without_top:+.2f})")

        n_remove = 0
        for i in range(len(all_sorted)):
            if sum(all_sorted[i + 1:]) <= 0:
                n_remove = i + 1
                break
        if n_remove > 0:
            print(f"  P&L turns negative after removing top {n_remove} trade(s)")


def section_city_date_concentration(resolved: list[dict]) -> None:
    _print_header("CITY-DATE CONCENTRATION")

    by_cd: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in resolved:
        by_cd[(t["city"], t["target_date"])].append(t)

    fmt = "  {:<25s} {:>6s} {:>5s} {:>6s} {:>10s} {:>10s} {:>8s}"
    print(fmt.format("City-Date", "Trades", "Wins", "Losses", "Capital", "Net P&L", "ROI%"))
    print("  " + "-" * 78)

    rows = []
    for (city, date_str), trades in sorted(by_cd.items(), key=lambda x: sum(t["net_pnl"] for t in x[1]), reverse=True):
        wins = sum(1 for t in trades if t["won"])
        losses = len(trades) - wins
        capital = sum(t["position_usd"] for t in trades)
        net = sum(t["net_pnl"] for t in trades)
        roi = net / capital * 100 if capital > 0 else 0
        rows.append((city, date_str, len(trades), wins, losses, capital, net, roi))

    for city, date_str, count, wins, losses, capital, net, roi in rows:
        label = f"{city} {date_str[5:]}"
        print(fmt.format(
            label, str(count), str(wins), str(losses),
            f"${capital:.0f}", f"${net:+.2f}", f"{roi:+.1f}%",
        ))

    multi = [(c, d, n, p) for c, d, n, _, _, _, p, _ in rows if n >= 2]
    if multi:
        corr_risk = sum(abs(p) for _, _, _, p in multi)
        print(f"\n  {len(multi)} city-dates with 2+ trades. Combined absolute exposure: ${corr_risk:.2f}")


def section_segment_breakdown(resolved: list[dict]) -> None:
    _print_header("SEGMENT BREAKDOWN (Side x Type)")

    dates = sorted(set(t["target_date"] for t in resolved))
    segments: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    segment_counts: dict[str, dict[str, tuple[int, int]]] = defaultdict(lambda: defaultdict(lambda: (0, 0)))

    for t in resolved:
        key = f"{t['side'].upper()} {t['market_type']}"
        d = t["target_date"]
        segments[key][d] += t["net_pnl"]
        segments[key]["total"] += t["net_pnl"]
        w, l = segment_counts[key][d]
        if t["won"]:
            segment_counts[key][d] = (w + 1, l)
        else:
            segment_counts[key][d] = (w, l + 1)
        w2, l2 = segment_counts[key]["total"]
        if t["won"]:
            segment_counts[key]["total"] = (w2 + 1, l2)
        else:
            segment_counts[key]["total"] = (w2, l2 + 1)

    cols = [d[5:] for d in dates] + ["Total"]
    date_keys = dates + ["total"]

    header = "  {:<16s}" + " {:>16s}" * len(cols)
    print(header.format("Segment", *cols))
    print("  " + "-" * (16 + 17 * len(cols)))

    for key in sorted(segments):
        row = []
        for dk in date_keys:
            pnl = segments[key].get(dk, 0)
            w, l = segment_counts[key].get(dk, (0, 0))
            if w + l > 0:
                row.append(f"${pnl:+.0f} ({w}W/{l}L)")
            else:
                row.append("—")
        print(("  {:<16s}" + " {:>16s}" * len(row)).format(key, *row))


def section_range_analysis(resolved: list[dict]) -> None:
    """Deep-dive into range contracts — why are they losing despite 61% win rate?"""
    range_trades = [t for t in resolved if t["market_type"] == "range"]
    if not range_trades:
        return

    _print_header("RANGE CONTRACT DEEP-DIVE")

    no_range = [t for t in range_trades if t["side"] == "no"]
    if not no_range:
        print("  No NO-side range trades.")
        return

    wins = sum(1 for t in no_range if t["won"])
    losses = len(no_range) - wins
    actual_wr = wins / len(no_range) * 100
    net_pnl = sum(t["net_pnl"] for t in no_range)
    avg_fill = statistics.mean(t.get("effective_price", t["market_price"]) for t in no_range)
    avg_model = statistics.mean(t["model_prob"] for t in no_range)
    # Break-even: need win rate > fill_price * (1 + fee) to profit
    breakeven_wr = avg_fill * (1 + TAKER_FEE) * 100

    print(f"  Range NO trades: {len(no_range)}  ({wins}W / {losses}L)")
    print(f"  Actual win rate:    {actual_wr:.1f}%")
    print(f"  Break-even WR:      {breakeven_wr:.1f}%  (at avg fill {avg_fill:.3f})")
    gap = actual_wr - breakeven_wr
    verdict = f"ABOVE by {gap:.1f}pp" if gap > 0 else f"BELOW by {abs(gap):.1f}pp ← losing"
    print(f"  Gap:                {verdict}")
    print(f"  Avg model prob:     {avg_model:.3f}  (model says range hits {avg_model*100:.1f}% of time)")
    print(f"  Net P&L:            ${net_pnl:+.2f}")

    # Per-price-bucket analysis
    print(f"\n  By fill price (NO side — higher price = harder to profit):")
    print(f"  {'Bucket':>10s}  {'N':>4s}  {'W/L':>7s}  {'WR':>5s}  {'BE':>5s}  {'Gap':>7s}  {'P&L':>8s}")
    print("  " + "-" * 60)
    buckets = [("<0.50", 0, 0.50), ("0.50-0.60", 0.50, 0.60),
               ("0.60-0.70", 0.60, 0.70), ("0.70-0.80", 0.70, 0.80), ("0.80+", 0.80, 1.0)]
    for label, lo, hi in buckets:
        bt = [t for t in no_range if lo <= t.get("effective_price", t["market_price"]) < hi]
        if not bt:
            continue
        bw = sum(1 for t in bt if t["won"])
        bpnl = sum(t["net_pnl"] for t in bt)
        bwr = bw / len(bt) * 100
        bfill = statistics.mean(t.get("effective_price", t["market_price"]) for t in bt)
        bbe = bfill * (1 + TAKER_FEE) * 100
        bgap = bwr - bbe
        print(f"  {label:>10s}  {len(bt):>4d}  {bw}W/{len(bt)-bw}L  {bwr:>4.0f}%  {bbe:>4.0f}%  {bgap:>+6.1f}pp  ${bpnl:>+7.2f}")

    # Per-edge-bucket analysis
    print(f"\n  By edge bucket:")
    print(f"  {'Bucket':>10s}  {'N':>4s}  {'W/L':>7s}  {'WR':>5s}  {'P&L':>8s}")
    print("  " + "-" * 44)
    edge_buckets = [("0.25+", 0.25, 9), ("0.20-0.25", 0.20, 0.25), ("0.15-0.20", 0.15, 0.20)]
    for label, lo, hi in edge_buckets:
        bt = [t for t in no_range if lo <= t["edge"] < hi]
        if not bt:
            continue
        bw = sum(1 for t in bt if t["won"])
        bpnl = sum(t["net_pnl"] for t in bt)
        bwr = bw / len(bt) * 100
        print(f"  {label:>10s}  {len(bt):>4d}  {bw}W/{len(bt)-bw}L  {bwr:>4.0f}%  ${bpnl:>+7.2f}")

    # Worst range trades
    worst = sorted(no_range, key=lambda t: t["net_pnl"])[:5]
    print(f"\n  Worst range trades (bottom 5):")
    fmt = "    {:<13s} {:<6s} {:<12s} MktP={:.2f} Mdl={:.2f} ActF={:<6s} P&L=${:+.2f}"
    for t in worst:
        th = f"{t['threshold_f']:.0f}-{t['threshold_hi_f']:.0f}F"
        actual = t.get("actual_high_f")
        actual_str = f"{actual:.1f}" if actual is not None else "?"
        print(fmt.format(
            t["city"][:12], t["target_date"][5:], th,
            t.get("effective_price", t["market_price"]),
            t["model_prob"], actual_str, t["net_pnl"],
        ))

    # Best range trades (sanity check — are they just lucking into wins?)
    best = sorted(no_range, key=lambda t: t["net_pnl"], reverse=True)[:3]
    print(f"\n  Best range trades (top 3):")
    for t in best:
        th = f"{t['threshold_f']:.0f}-{t['threshold_hi_f']:.0f}F"
        actual = t.get("actual_high_f")
        actual_str = f"{actual:.1f}" if actual is not None else "?"
        print(fmt.format(
            t["city"][:12], t["target_date"][5:], th,
            t.get("effective_price", t["market_price"]),
            t["model_prob"], actual_str, t["net_pnl"],
        ))


def section_confidence_breakdown(resolved: list[dict]) -> None:
    _print_header("CONFIDENCE LEVEL ACCURACY")

    by_conf: dict[str, list[dict]] = defaultdict(list)
    for t in resolved:
        by_conf[t.get("confidence", "unknown")].append(t)

    fmt = "  {:<10s} {:>6s} {:>5s} {:>6s} {:>8s} {:>10s} {:>10s} {:>10s}"
    print(fmt.format("Confidence", "Trades", "Wins", "Losses", "WinRate", "Capital", "Net P&L", "Avg Edge"))
    print("  " + "-" * 76)

    for conf in ["high", "medium", "low", "unknown"]:
        trades = by_conf.get(conf, [])
        if not trades:
            continue
        wins = sum(1 for t in trades if t["won"])
        losses = len(trades) - wins
        capital = sum(t["position_usd"] for t in trades)
        net = sum(t["net_pnl"] for t in trades)
        avg_edge = statistics.mean(t["edge"] for t in trades)
        wr = wins / len(trades) * 100

        print(fmt.format(
            conf, str(len(trades)), str(wins), str(losses),
            f"{wr:.0f}%", f"${capital:.0f}", f"${net:+.2f}", f"{avg_edge:+.3f}",
        ))


def section_trade_detail(resolved: list[dict]) -> None:
    _print_header("TRADE-BY-TRADE DETAIL (sorted by P&L)")

    sorted_trades = sorted(resolved, key=lambda t: t["net_pnl"], reverse=True)

    fmt = "  {:<14s} {:<6s} {:<5s} {:<3s} {:<10s} {:>5s} {:>5s} {:>6s} {:>5s} {:>7s} {:>9s} {:>4s}"
    print(fmt.format("City", "Date", "Type", "Sd", "Threshold", "MktP", "Mdl", "Edge", "Size", "ActF", "Net P&L", "Won"))
    print("  " + "-" * 98)

    for t in sorted_trades:
        th = f"{t['threshold_f']:.0f}F"
        if t["market_type"] in ("range", "exact"):
            th = f"{t['threshold_f']:.0f}-{t['threshold_hi_f']:.0f}F"

        actual = t.get("actual_high_f")
        actual_str = f"{actual:.1f}" if actual is not None else "?"

        city = t["city"][:13]
        print(fmt.format(
            city,
            t["target_date"][5:],
            t["market_type"][:5],
            t["side"].upper(),
            th,
            f"{t.get('effective_price', t['market_price']):.2f}",
            f"{t['model_prob']:.2f}",
            f"{t['edge']:+.3f}",
            f"${t['position_usd']:.0f}",
            actual_str,
            f"${t['net_pnl']:+.2f}",
            "Y" if t["won"] else "N",
        ))


def section_insights(resolved: list[dict]) -> None:
    _print_header("STRATEGY INSIGHTS")

    # YES vs NO
    yes_trades = [t for t in resolved if t["side"] == "yes"]
    no_trades = [t for t in resolved if t["side"] == "no"]

    if yes_trades:
        yes_wins = sum(1 for t in yes_trades if t["won"])
        yes_pnl = sum(t["net_pnl"] for t in yes_trades)
        print(f"  YES-side: {yes_wins}W/{len(yes_trades)-yes_wins}L, P&L ${yes_pnl:+.2f}")
    if no_trades:
        no_wins = sum(1 for t in no_trades if t["won"])
        no_pnl = sum(t["net_pnl"] for t in no_trades)
        print(f"  NO-side:  {no_wins}W/{len(no_trades)-no_wins}L, P&L ${no_pnl:+.2f}")

    # Winning vs losing edge
    winners = [t for t in resolved if t["won"]]
    losers = [t for t in resolved if not t["won"]]
    if winners:
        avg_w_edge = statistics.mean(t["edge"] for t in winners)
        avg_w_price = statistics.mean(t.get("effective_price", t["market_price"]) for t in winners)
        print(f"\n  Winners ({len(winners)}): avg edge {avg_w_edge:+.3f}, avg fill price {avg_w_price:.3f}")
    if losers:
        avg_l_edge = statistics.mean(t["edge"] for t in losers)
        avg_l_price = statistics.mean(t.get("effective_price", t["market_price"]) for t in losers)
        print(f"  Losers  ({len(losers)}): avg edge {avg_l_edge:+.3f}, avg fill price {avg_l_price:.3f}")

    # Top/bottom cities
    city_pnl: dict[str, float] = defaultdict(float)
    city_count: dict[str, int] = defaultdict(int)
    for t in resolved:
        city_pnl[t["city"]] += t["net_pnl"]
        city_count[t["city"]] += 1

    sorted_cities = sorted(city_pnl.items(), key=lambda x: x[1], reverse=True)
    print(f"\n  Top 5 cities:")
    for city, pnl in sorted_cities[:5]:
        tier = CITY_TIERS.get(city, "?")
        print(f"    {city:15s} (tier {tier}): ${pnl:+.2f} over {city_count[city]} trades")
    print(f"  Bottom 5 cities:")
    for city, pnl in sorted_cities[-5:]:
        tier = CITY_TIERS.get(city, "?")
        print(f"    {city:15s} (tier {tier}): ${pnl:+.2f} over {city_count[city]} trades")

    # What-if: NO-only
    if yes_trades:
        no_only_pnl = sum(t["net_pnl"] for t in no_trades)
        total_pnl = sum(t["net_pnl"] for t in resolved)
        print(f"\n  What-if NO-only: ${no_only_pnl:+.2f} vs actual ${total_pnl:+.2f}")
        print(f"  YES-side drag: ${total_pnl - no_only_pnl:+.2f}")

    # Edge buckets
    edge_buckets: dict[str, list[dict]] = defaultdict(list)
    for t in resolved:
        e = t["edge"]
        if e >= 0.40:
            bucket = "0.40+"
        elif e >= 0.30:
            bucket = "0.30-0.40"
        elif e >= 0.20:
            bucket = "0.20-0.30"
        elif e >= 0.15:
            bucket = "0.15-0.20"
        else:
            bucket = "<0.15"
        edge_buckets[bucket].append(t)

    print(f"\n  P&L by edge bucket:")
    for bucket in ["0.40+", "0.30-0.40", "0.20-0.30", "0.15-0.20", "<0.15"]:
        trades = edge_buckets.get(bucket, [])
        if not trades:
            continue
        wins = sum(1 for t in trades if t["won"])
        pnl = sum(t["net_pnl"] for t in trades)
        wr = wins / len(trades) * 100
        print(f"    edge {bucket:>9s}: {wins}W/{len(trades)-wins}L ({wr:.0f}%), P&L ${pnl:+.2f}")


def section_resolution_mismatch(resolved: list[dict], outcomes_by_market: dict, outcomes_by_key: dict) -> None:
    """Compare Polymarket resolution vs Open-Meteo archive temperature inference."""
    _print_header("RESOLUTION SOURCE MISMATCH (Polymarket vs Open-Meteo)")

    agree = 0
    disagree = 0
    disagree_trades: list[dict] = []
    polymarket_only = 0

    for t in resolved:
        market_id = t.get("market_id", "")
        outcome = outcomes_by_market.get(market_id)

        # Get Polymarket resolution
        poly_won = None
        if outcome and "winner" in outcome:
            poly_winner = outcome["winner"]
            our_side = t["side"].capitalize()
            poly_won = our_side == poly_winner

        if poly_won is None:
            continue

        # Get Open-Meteo inference
        ome_won = None
        key = (t["city"], t["target_date"])
        ome_outcome = outcomes_by_key.get(key)
        if ome_outcome and ome_outcome.get("actual_high_f") is not None:
            ome_won = _check_outcome(
                ome_outcome["actual_high_f"],
                t["market_type"],
                t["threshold_f"],
                t["threshold_hi_f"],
                t["side"],
            )

        if ome_won is None:
            polymarket_only += 1
            continue

        if poly_won == ome_won:
            agree += 1
        else:
            disagree += 1
            disagree_trades.append({
                **t,
                "poly_won": poly_won,
                "ome_won": ome_won,
                "actual_f": ome_outcome.get("actual_high_f"),
            })

    total = agree + disagree
    if total == 0:
        print("  No trades with both Polymarket and Open-Meteo resolution available.")
        return

    pct = disagree / total * 100
    print(f"  Trades with both sources: {total}")
    print(f"  Agree:    {agree} ({agree/total*100:.0f}%)")
    print(f"  DISAGREE: {disagree} ({pct:.0f}%)")
    if polymarket_only:
        print(f"  Polymarket-only (no temp data): {polymarket_only}")

    if disagree_trades:
        # P&L impact: what would P&L be if we used Open-Meteo as truth?
        poly_pnl = sum(t["net_pnl"] for t in resolved)
        ome_delta = 0.0
        print(f"\n  Disagreements (Polymarket won vs Open-Meteo would say):")
        fmt = "    {:<13s} {:<6s} {:<5s} {:<4s} {:<10s} {:>8s} {:>8s} {:>10s}"
        print(fmt.format("City", "Date", "Type", "Side", "Threshold", "Actual F", "Poly", "OME"))
        for t in sorted(disagree_trades, key=lambda x: abs(x["net_pnl"]), reverse=True):
            th = f"{t['threshold_f']:.0f}F"
            if t["market_type"] in ("range", "exact"):
                th = f"{t['threshold_f']:.0f}-{t['threshold_hi_f']:.0f}F"
            poly_result = "WIN" if t["poly_won"] else "LOSS"
            ome_result = "WIN" if t["ome_won"] else "LOSS"
            print(fmt.format(
                t["city"][:12], t["target_date"][5:], t["market_type"][:5],
                t["side"].upper(), th,
                f"{t['actual_f']:.1f}" if t["actual_f"] else "?",
                poly_result, ome_result,
            ))
            # Compute what P&L WOULD be under Open-Meteo
            _, ome_net = _compute_pnl(t, t["ome_won"])
            ome_delta += ome_net - t["net_pnl"]

        print(f"\n  Current P&L (Polymarket truth): ${poly_pnl:+.2f}")
        print(f"  If Open-Meteo were truth: ${poly_pnl + ome_delta:+.2f} (delta: ${ome_delta:+.2f})")
        print(f"\n  WARNING: {pct:.0f}% disagreement rate means the model is predicting")
        print(f"  a different temperature distribution than what Polymarket resolves against.")


def section_naive_no_baseline(resolved: list[dict]) -> None:
    """Compare model-selected NO trades against a naive 'always bet NO' baseline."""
    _print_header("NAIVE NO BASELINE — IS THE MODEL ADDING VALUE?")

    exact_no = [t for t in resolved if t["market_type"] == "exact" and t["side"] == "no"]
    if not exact_no:
        print("  No exact-bin NO trades to analyze.")
        return

    wins = sum(1 for t in exact_no if t["won"])
    losses = len(exact_no) - wins
    actual_wr = wins / len(exact_no) * 100
    actual_pnl = sum(t["net_pnl"] for t in exact_no)

    # Naive base rate: for exact bins (~1.8°F), P(temp lands in any specific bin) ≈ 10-15%
    # So P(NO wins) ≈ 85-90%. But our model SELECTS bins, so the base rate for
    # selected bins differs from random bins.
    # Better baseline: what if we bet NO on EVERY exact bin at market price?
    # We can't compute this exactly (we don't have all bins), but we can check
    # if our win rate exceeds the implied base rate from the fill prices.
    avg_no_price = statistics.mean(
        t.get("effective_price", t["market_price"]) for t in exact_no
    )
    # Breakeven: need to win often enough that wins cover losses + fees
    # Win payout per $1: (1 - price) / price. Loss payout: -$1
    # Breakeven: WR * (1-p)/p = (1-WR) * 1 + TAKER_FEE
    # WR * (1-p)/p = 1 - WR + fee
    # WR * [(1-p)/p + 1] = 1 + fee
    # WR * (1/p) = 1 + fee
    # WR = p * (1 + fee)
    breakeven_wr = avg_no_price * (1 + TAKER_FEE) * 100

    print(f"  Exact-bin NO trades: {len(exact_no)}")
    print(f"  Win rate:   {actual_wr:.1f}% ({wins}W/{losses}L)")
    print(f"  Net P&L:    ${actual_pnl:+.2f}")
    print(f"  Avg fill:   ${avg_no_price:.3f}")
    print(f"  Breakeven:  {breakeven_wr:.1f}% (at avg fill price)")

    if actual_wr > breakeven_wr:
        print(f"  ABOVE breakeven by {actual_wr - breakeven_wr:.1f}pp")
    else:
        print(f"  BELOW breakeven by {breakeven_wr - actual_wr:.1f}pp")

    # Naive "always bet NO at market price" on every exact bin
    # Group by (city, date) and count how many bins exist
    city_date_bins: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for t in exact_no:
        city_date_bins[(t["city"], t["target_date"])].append(t)

    # Check if model selection helps — do selected bins win more than random?
    # Compare: model's win rate vs the price-implied NO probability
    price_implied_no_wr = (1.0 - avg_no_price) * 100  # if market is efficient, NO wins this often
    print(f"\n  Market-implied NO win rate: {price_implied_no_wr:.1f}%")
    print(f"  Model-selected win rate:   {actual_wr:.1f}%")
    if actual_wr > price_implied_no_wr:
        print(f"  Model BEATS market-implied rate by {actual_wr - price_implied_no_wr:.1f}pp")
    else:
        print(f"  Model TRAILS market-implied rate by {price_implied_no_wr - actual_wr:.1f}pp")

    # Per-price-bucket analysis
    print(f"\n  Breakeven by fill price bucket:")
    price_buckets: dict[str, list[dict]] = defaultdict(list)
    for t in exact_no:
        p = t.get("effective_price", t["market_price"])
        if p < 0.50:
            bucket = "<0.50"
        elif p < 0.65:
            bucket = "0.50-0.65"
        elif p < 0.75:
            bucket = "0.65-0.75"
        elif p < 0.85:
            bucket = "0.75-0.85"
        else:
            bucket = "0.85+"
        price_buckets[bucket].append(t)

    for bucket in ["<0.50", "0.50-0.65", "0.65-0.75", "0.75-0.85", "0.85+"]:
        trades = price_buckets.get(bucket, [])
        if not trades:
            continue
        w = sum(1 for t in trades if t["won"])
        wr = w / len(trades) * 100
        avg_p = statistics.mean(t.get("effective_price", t["market_price"]) for t in trades)
        be = avg_p * (1 + TAKER_FEE) * 100
        pnl = sum(t["net_pnl"] for t in trades)
        status = "PROFITABLE" if wr > be else "UNPROFITABLE"
        print(f"    price {bucket:>9s}: {w}W/{len(trades)-w}L ({wr:.0f}%), "
              f"BE={be:.0f}%, P&L ${pnl:+.2f} [{status}]")


def main() -> None:
    parser = argparse.ArgumentParser(description="WeatherArb granular P&L analysis")
    parser.add_argument("--date", help="Filter to a single target date (e.g. 2026-04-20)")
    parser.add_argument("--since", help="Only include target_date >= YYYY-MM-DD")
    parser.add_argument("--until", help="Only include target_date <= YYYY-MM-DD")
    parser.add_argument("--model-version", help="Filter to trades logged under this model version (e.g. v6)")
    args = parser.parse_args()

    trades = _load_jsonl(PAPER_TRADES)
    outcomes = _load_jsonl(OUTCOMES)

    # --date is shorthand for --since X --until X
    since = args.date or args.since
    until = args.date or args.until
    if since:
        trades = [t for t in trades if t["target_date"] >= since]
    if until:
        trades = [t for t in trades if t["target_date"] <= until]
    if args.model_version:
        trades = [t for t in trades if t.get("model_version") == args.model_version]

    outcomes_by_market: dict[str, dict] = {}
    outcomes_by_key: dict[tuple[str, str], dict] = {}
    for rec in outcomes:
        if "market_id" in rec:
            outcomes_by_market[rec["market_id"]] = rec
        outcomes_by_key[(rec["city"], rec["target_date"])] = rec

    resolved = _resolve_trades(trades, outcomes_by_market, outcomes_by_key)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n  WeatherArb P&L Analysis  [{ts}]")
    print(f"  Trades: {len(trades)} total, {len(resolved)} resolved, {len(trades)-len(resolved)} pending")
    if args.date:
        print(f"  Filter: {args.date}")
    elif since or until:
        date_range = f"{since or '(start)'} → {until or '(now)'}"
        print(f"  Filter: {date_range}")
    if args.model_version:
        print(f"  Model version: {args.model_version}")

    if not resolved:
        print("\n  No resolved trades to analyse.")
        return

    poly_resolved = [t for t in resolved if t.get("resolution_source") == "polymarket"]
    inferred = [t for t in resolved if t.get("resolution_source") == "inferred"]
    poly_pnl = sum(t["net_pnl"] for t in poly_resolved)
    poly_wins = sum(1 for t in poly_resolved if t["won"])

    print(f"\n  Resolution: {len(poly_resolved)} via Polymarket (ground truth), {len(inferred)} inferred from temp")
    print(f"  Polymarket P&L: ${poly_pnl:+.2f} ({poly_wins}W/{len(poly_resolved)-poly_wins}L)")
    if inferred:
        inf_pnl = sum(t["net_pnl"] for t in inferred)
        inf_wins = sum(1 for t in inferred if t["won"])
        print(f"  Inferred P&L:   ${inf_pnl:+.2f} ({inf_wins}W/{len(inferred)-inf_wins}L)  [unreliable — temp source may differ from Polymarket]")

    section_daily_summary(resolved)
    section_robustness(resolved)
    section_city_date_concentration(resolved)
    section_segment_breakdown(resolved)
    section_range_analysis(resolved)
    section_confidence_breakdown(resolved)
    section_trade_detail(resolved)
    section_insights(resolved)
    section_resolution_mismatch(resolved, outcomes_by_market, outcomes_by_key)
    section_naive_no_baseline(resolved)
    print()


if __name__ == "__main__":
    main()
