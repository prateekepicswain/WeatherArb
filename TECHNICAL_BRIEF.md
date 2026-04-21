# WeatherArb Technical Brief

**Date:** 2026-04-20
**Model version:** v3 (deployed 2026-04-20)
**Status:** Paper trading / forward backtesting. No live capital deployed.

---

## 1. Thesis

Bet against mispriced weather contracts on Polymarket by comparing market-implied probabilities to GFS ensemble forecasts from Open-Meteo.

The bot discovers Polymarket temperature contracts (exceedance, range, exact), fetches 31-member GFS ensemble forecasts for each city, fits a Gaussian to the ensemble members to estimate event probability, identifies contracts where model probability diverges from market price by more than 15 cents, sizes positions via fractional Kelly criterion, and validates orderbook depth before logging paper trades.

The core bet is that a free public weather model (GFS), run through a Gaussian CDF with empirical error corrections, can systematically outpredict the thin Polymarket weather market. The strategy heavily favors NO-side trades on narrow-bin exact markets, where the base rate already favors NO (any given 1-2 degree bin is unlikely) and the model's role is to confirm or reject the market's implied probability.

**Unresolved question:** Whether the NO-side win rate represents genuine model alpha or is mostly base rate. The model-vs-market Brier comparison (added in v3) is intended to answer this but has no data yet.

---

## 2. Markets Traded

**Venue:** Polymarket (via CLOB API). Simmer-sdk path exists as fallback but Gamma API doesn't index weather markets.

**Contract types:**

| Type | Question format | Bin width | Example |
|---|---|---|---|
| exceedance | "Will the highest temperature in {city} be {X}°F or higher on {date}?" | one-sided | "...be 80°F or higher..." |
| range | "Will the highest temperature in {city} be between {X}-{Y}°F on {date}?" | varies (~2-5°F) | "...be between 84-86°F..." |
| exact | "Will the highest temperature in {city} be {X}°C on {date}?" | ~1.8°F (1°C converted) | "...be 30°C..." → [85.1, 86.9°F) |

**Cities covered:** 34 cities with coordinates in `config.py`. 12 US, 22 international. 15 cities have per-city bias corrections. Parsing handles 57 city name aliases (including misspellings like "Kuala Lampur", "San Fransisco").

**Market discovery code** — the CLOB path (`scanner.py:502-560`):

```python
def discover_clob_weather_contracts() -> list[WeatherContract]:
    """Discover weather contracts directly from the Polymarket CLOB API.

    Paginates through ``clob.polymarket.com/sampling-markets``, filters for
    active weather markets, and parses each into a WeatherContract with
    token IDs already populated (no Gamma API needed).

    Returns contracts sorted by date (soonest first).
    """
    contracts: list[WeatherContract] = []
    seen_ids: set[str] = set()
    cursor = ""
    pages = 0
    max_pages = 25  # safety limit

    while pages < max_pages:
        params: dict[str, str] = {}
        if cursor:
            params["next_cursor"] = cursor

        try:
            resp = httpx.get(CLOB_SAMPLING_URL, params=params, timeout=10.0)
            if resp.status_code != 200:
                logger.debug("CLOB sampling-markets returned %d (end of pagination)", resp.status_code)
                break
            data = resp.json()
        except Exception:
            logger.warning("CLOB sampling-markets request failed", exc_info=True)
            break

        markets = data.get("data", [])
        if not markets:
            break

        for m in markets:
            # Quick filter: only active, unclosed markets mentioning temperature
            if not m.get("active") or m.get("closed"):
                continue
            q = m.get("question", "").lower()
            if "temperature" not in q:
                continue

            cond_id = m.get("condition_id", "")
            if cond_id in seen_ids:
                continue

            contract = parse_clob_weather_market(m)
            if contract is not None:
                seen_ids.add(cond_id)
                contracts.append(contract)

        pages += 1
        cursor = data.get("next_cursor", "")
        if not cursor:
            break

    contracts.sort(key=lambda c: (c.date, c.city))
    logger.info("CLOB discovery: %d weather contracts from %d pages", len(contracts), pages)
    return contracts
```

**CLOB question parser** — handles three regex patterns (`scanner.py:367-499`):

```python
# "Will the highest temperature in {city} be between {lo}-{hi}°{unit} on {month} {day}?"
_PATTERN_CLOB_RANGE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"between\s+(?P<lo>\d+(?:\.\d+)?)\s*-\s*(?P<hi>\d+(?:\.\d+)?)\s*"
    r"°(?P<unit>[FC])\s+on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

# "Will the highest temperature in {city} be {temp}°{unit} or higher on {month} {day}?"
_PATTERN_CLOB_EXCEEDANCE = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*°(?P<unit>[FC])\s+or\s+higher\s+"
    r"on\s+(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)

# "Will the highest temperature in {city} be {temp}°{unit} on {month} {day}?"
_PATTERN_CLOB_EXACT = re.compile(
    r"highest temperature in (?P<city>[A-Za-z\s.]+?)\s+be\s+"
    r"(?P<temp>\d+(?:\.\d+)?)\s*°(?P<unit>[FC])\s+on\s+"
    r"(?P<date_text>[A-Za-z]+\s+\d{1,2})",
    re.IGNORECASE,
)


def parse_clob_weather_market(market_data: dict) -> WeatherContract | None:
    """Parse a raw CLOB sampling-markets dict into a WeatherContract.

    Handles the three Polymarket weather question formats:
      - "be X°F or higher" -> exceedance
      - "be between X-Y°F" -> range
      - "be X°C" -> exact

    Converts °C to °F internally. Token IDs are extracted directly from the
    CLOB ``tokens`` array.
    """
    question = market_data.get("question", "")
    if not question:
        return None

    q_lower = question.lower()
    if "temperature" not in q_lower:
        return None

    city: str | None = None
    market_type: str = "exceedance"
    threshold_f: float = 0.0
    threshold_hi_f: float = 0.0
    date_str: str | None = None

    # --- Try range pattern first (most specific) ---
    m = _PATTERN_CLOB_RANGE.search(question)
    if m:
        city = _resolve_city(m.group("city"))
        unit = m.group("unit").upper()
        lo = float(m.group("lo"))
        hi = float(m.group("hi"))
        if unit == "C":
            lo, hi = _c_to_f(lo), _c_to_f(hi)
        threshold_f = lo
        threshold_hi_f = hi
        market_type = "range"
        date_str = _parse_date(m.group("date_text"))

    # --- Try exceedance pattern ---
    if not date_str:
        m = _PATTERN_CLOB_EXCEEDANCE.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            unit = m.group("unit").upper()
            temp = float(m.group("temp"))
            if unit == "C":
                temp = _c_to_f(temp)
            threshold_f = temp
            threshold_hi_f = 0.0
            market_type = "exceedance"
            date_str = _parse_date(m.group("date_text"))

    # --- Try exact pattern (least specific -- must come last) ---
    if not date_str:
        m = _PATTERN_CLOB_EXACT.search(question)
        if m:
            city = _resolve_city(m.group("city"))
            unit = m.group("unit").upper()
            temp = float(m.group("temp"))
            if unit == "C":
                # "exactly 30°C" -> range [29.5°C, 30.5°C) in °F
                threshold_f = _c_to_f(temp - 0.5)
                threshold_hi_f = _c_to_f(temp + 0.5)
            else:
                # "exactly 86°F" -> range [85.5, 86.5)
                threshold_f = temp - 0.5
                threshold_hi_f = temp + 0.5
            market_type = "exact"
            date_str = _parse_date(m.group("date_text"))

    if city is None or date_str is None:
        return None

    # --- Extract token IDs and prices from CLOB tokens array ---
    tokens = market_data.get("tokens", [])
    yes_token_id = ""
    no_token_id = ""
    yes_price = 0.0
    no_price = 0.0

    for tok in tokens:
        outcome = tok.get("outcome", "").lower()
        if outcome == "yes":
            yes_token_id = str(tok.get("token_id", ""))
            yes_price = float(tok.get("price", 0))
        elif outcome == "no":
            no_token_id = str(tok.get("token_id", ""))
            no_price = float(tok.get("price", 0))

    slug = market_data.get("market_slug", "")
    polymarket_url = f"https://polymarket.com/event/{slug}" if slug else ""

    return WeatherContract(
        market_id=market_data.get("condition_id", ""),
        question=question,
        city=city,
        threshold_f=round(threshold_f, 2),
        date=date_str,
        yes_price=yes_price,
        no_price=no_price,
        volume=0.0,
        resolves_at=market_data.get("end_date_iso", ""),
        market_type=market_type,
        threshold_hi_f=round(threshold_hi_f, 2),
        yes_token_id=yes_token_id,
        no_token_id=no_token_id,
        polymarket_url=polymarket_url,
    )
```

**Known issue:** The simmer-sdk path's `discover_weather_contracts` also exists (`scanner.py:639-701`) and searches with 14 queries, but Gamma API (`fetch_token_ids`, `scanner.py:563-609`) does not index weather markets, so this path cannot retrieve token IDs needed for depth checks. The CLOB path gets token IDs directly from the API response.

**Known issue:** `analyze.py:215` still uses `config.warm_bias_f` instead of `CITY_BIAS_F` for per-city bias. This file was not updated when `main.py` was switched to per-city bias.

---

## 3. Forecast Data

**Source:** Open-Meteo GFS Ensemble API (free, no key required).

- 31 ensemble members (control + member01-member30)
- `temperature_2m_max` in Fahrenheit
- 7 forecast days returned, but only days 0-2 are used (`max_forecast_days=2`)
- 5-minute in-memory cache per (lat, lon), rounded to 4 decimal places

**Fetch code** (`noaa.py:22-87`):

```python
def fetch_ensemble(lat: float, lon: float) -> dict:
    """Fetch raw ensemble forecast data from Open-Meteo.

    Returns:
        dict with keys:
            dates   - list[str]  e.g. ["2026-04-16", "2026-04-17", ...]
            members - list[list[float]]  members[i] is the 31 ensemble values for date i
    """
    # Check cache first
    cache_key = (round(lat, 4), round(lon, 4))
    now = time.monotonic()
    if cache_key in _ensemble_cache:
        cached_time, cached_result = _ensemble_cache[cache_key]
        if now - cached_time < _CACHE_TTL:
            return cached_result

    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "temperature_2m_max",
        "models": "gfs_seamless",
        "forecast_days": 7,
        "temperature_unit": "fahrenheit",
    }

    resp = httpx.get(OPEN_METEO_URL, params=params, timeout=10.0)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Open-Meteo API returned {resp.status_code}: {resp.text[:200]}"
        )

    data = resp.json()

    # Validate response structure
    if "daily" not in data:
        raise RuntimeError("Open-Meteo response missing 'daily' key")
    daily = data["daily"]
    if "time" not in daily:
        raise RuntimeError("Open-Meteo response missing 'daily.time' key")
    dates = daily["time"]

    # Collect all member keys: temperature_2m_max (control), temperature_2m_max_member01, ...
    member_keys = sorted(
        k for k in daily if k.startswith("temperature_2m_max")
    )
    if len(member_keys) < 2:
        raise RuntimeError(
            f"Expected multiple ensemble members, got {len(member_keys)} keys"
        )

    num_days = len(dates)
    members: list[list[float]] = []
    for day_idx in range(num_days):
        day_values = []
        for k in member_keys:
            v = daily[k][day_idx]
            if v is None:
                continue
            day_values.append(float(v))
        if not day_values:
            raise RuntimeError(f"All ensemble members are None for {dates[day_idx]}")
        members.append(day_values)

    result = {"dates": dates, "members": members}
    _ensemble_cache[cache_key] = (now, result)
    return result
```

**Bias correction** applied in `estimate_probability` (`noaa.py:242`):

```python
corrected = [v - bias_f for v in day["members"]]
```

Where `bias_f` comes from `CITY_BIAS_F.get(city, 0.0)` in `main.py`. Positive bias means model runs hot, so we subtract. The bias values are:

```python
CITY_BIAS_F: dict[str, float] = {
    # Model runs cold (underpredicts actual high)
    "NYC":           -3.0,
    "LA":            -3.2,
    "Denver":        -1.8,
    "San Francisco": -1.4,
    "Paris":         -0.7,
    "Seoul":         -1.3,
    "Miami":         -0.8,
    "Chicago":       -0.5,
    "Toronto":       -0.3,
    "Atlanta":       -0.2,
    # Model runs hot (overpredicts actual high)
    "Hong Kong":      1.6,
    "Houston":        1.9,
    "Karachi":        2.4,
    "Seattle":        1.1,
    "Dallas":         0.4,
}
```

**Known issue:** These bias corrections were seeded from exactly 1 observation per city (April 16-17 actuals, 16 city-days total), then damped 50%. The sample is too small to be statistically meaningful.

**Known issue:** The `warm_bias_f` field still exists in `Config` (default 0.0, loadable from `WARM_BIAS_F` env var) but is no longer read by `main.py` since the switch to per-city bias. It is dead config. `analyze.py` still uses it.

**Outcome resolution** uses a separate API — Open-Meteo Archive (`archive-api.open-meteo.com/v1/archive`). This is a different data source than the forecast API. The forecast uses GFS grid interpolation; the archive uses its own interpolation. There may be systematic differences between the two for any given city coordinate.

---

## 4. Probability Model

Three probability modes exist. Exceedance uses discrete counting; range and exact use Gaussian CDF integration.

**Exceedance** (`noaa.py:90-103`) — simple member counting, no smoothing:

```python
def compute_exceedance_prob(members: list[float], threshold: float) -> float:
    """Fraction of ensemble members that meet or exceed the threshold.

    Args:
        members:   List of 31 ensemble temperature values (Fahrenheit).
        threshold: Temperature threshold to compare against.

    Returns:
        Float between 0.0 and 1.0.
    """
    if not members:
        return 0.0
    count = sum(1 for v in members if v >= threshold)
    return count / len(members)
```

**Range/exact** (`noaa.py:123-144`) — Gaussian CDF with empirical error floor:

```python
def compute_range_prob_smoothed(members: list[float], lo: float, hi: float) -> float:
    """Gaussian approximation for range probability.

    Fits a normal distribution to ensemble members and integrates over [lo, hi).
    Uses an empirical error floor for sigma to avoid overconfidence -- the GFS
    ensemble std (~0.8°F) underestimates true forecast error (~3°F MAE).
    """
    if not members:
        return 0.0
    mu = statistics.mean(members)
    ensemble_std = max(statistics.stdev(members) if len(members) > 1 else 1.0, 0.5)
    # Empirical error floor: GFS ensemble spread underestimates actual forecast
    # uncertainty. True forecast MAE ~ 2.9°F -> use floor of 2.5°F to prevent
    # the Gaussian from assigning 80%+ to narrow 1-2°F bins.
    EMPIRICAL_ERROR_FLOOR = 2.5
    sigma = max(ensemble_std, EMPIRICAL_ERROR_FLOOR)
    from math import erf, sqrt

    def norm_cdf(x: float) -> float:
        return 0.5 * (1 + erf((x - mu) / (sigma * sqrt(2))))

    return norm_cdf(hi) - norm_cdf(lo)
```

**Dispatch** (`noaa.py:196-257`):

```python
def estimate_probability(
    city: str,
    date: str,
    threshold: float,
    city_coords: dict[str, tuple[float, float]],
    market_type: str = "exceedance",
    threshold_hi: float | None = None,
    bias_f: float = 0.0,
) -> float:
    """Estimate probability for a city's max temp on a given date.

    Supports three market types:
        - "exceedance": P(temp >= threshold)  -- discrete member counting
        - "range":      P(threshold <= temp < threshold_hi)  -- Gaussian smoothed
        - "exact":      P(threshold <= temp < threshold_hi)  -- Gaussian smoothed

    Applies configurable bias correction (subtracts ``bias_f`` from each member)
    before comparing against the threshold(s).  Default is 0.0 (no correction).
    """
    if market_type in ("range", "exact") and threshold_hi is None:
        raise ValueError(
            f"threshold_hi is required for market_type='{market_type}'"
        )

    forecasts = get_forecast(city, city_coords)

    for day in forecasts:
        if day["date"] == date:
            corrected = [v - bias_f for v in day["members"]]
            if market_type == "exceedance":
                return compute_exceedance_prob(corrected, threshold)
            elif market_type in ("range", "exact"):
                return compute_range_prob_smoothed(corrected, threshold, threshold_hi)  # type: ignore[arg-type]
            else:
                raise ValueError(
                    f"Unknown market_type '{market_type}'. "
                    f"Expected 'exceedance', 'range', or 'exact'."
                )

    available = [d["date"] for d in forecasts]
    raise ValueError(
        f"Date {date} not in forecast range for {city}. "
        f"Available dates: {available}"
    )
```

**Dead code:** `compute_range_prob` (`noaa.py:106-120`) exists but is never called. It does discrete counting for ranges (same approach as exceedance). It was replaced by `compute_range_prob_smoothed`.

```python
def compute_range_prob(members: list[float], lo: float, hi: float) -> float:
    """Fraction of ensemble members within [lo, hi).

    Args:
        members: List of ensemble temperature values (Fahrenheit).
        lo: Lower bound (inclusive).
        hi: Upper bound (exclusive).

    Returns:
        Float between 0.0 and 1.0.
    """
    if not members:
        return 0.0
    count = sum(1 for v in members if lo <= v < hi)
    return count / len(members)
```

**Inconsistency:** Exceedance markets still use discrete 1/31 member counting, while range/exact use Gaussian smoothing. There is no empirical error floor applied to exceedance probabilities. A threshold that falls between two ensemble members gets a step-function probability, not a smooth one.

**Known issue:** The `EMPIRICAL_ERROR_FLOOR = 2.5` is a magic number derived from observing that the April 16-17 backtest had MAE ~2.9°F. It is not dynamically calibrated.

---

## 5. Edge Detection and Position Sizing

The full evaluate/size/depth pipeline is in `strategy.py`.

**Edge calculation and side selection** (`strategy.py:72-188`):

```python
def evaluate_contract(
    contract: WeatherContract,
    noaa_prob: float,
    config: Config,
    ensemble_std: float | None = None,
) -> Signal | None:
    """Evaluate a single contract against the NOAA probability estimate.

    Returns a Signal when a tradeable edge exists, or None otherwise.
    """
    # ---- Forecast horizon gate ----
    try:
        contract_date = date.fromisoformat(contract.date)
    except ValueError:
        return None

    days_out = (contract_date - date.today()).days
    if days_out < 0 or days_out > config.max_forecast_days:
        return None

    # ---- Edge calculation for both sides ----
    yes_edge = noaa_prob - contract.yes_price
    no_edge = (1.0 - noaa_prob) - contract.no_price

    # ---- Exact market gate: only allow NO side ----
    # Exact bins (~1.8°F) are too narrow for model MAE (~2.9°F).
    # YES on exact requires the temp to land in a tiny window -- model can't
    # reliably predict that. NO on exact (betting it WON'T be exactly X°F)
    # is structurally sound.
    if contract.market_type == "exact":
        if no_edge >= config.min_edge:
            side = "no"
            edge = no_edge
            p_win = 1.0 - noaa_prob
            market_price = contract.no_price
        else:
            return None
    # ---- Pick the side with the larger edge ----
    elif yes_edge >= no_edge:
        side = "yes"
        edge = yes_edge
        p_win = noaa_prob
        market_price = contract.yes_price
    else:
        side = "no"
        edge = no_edge
        p_win = 1.0 - noaa_prob
        market_price = contract.no_price

    # ---- YES-side edge premium ----
    # YES trades have 10% historical win rate -- require extra edge to take them.
    YES_EDGE_PREMIUM = 0.10
    if side == "yes" and edge < config.min_edge + YES_EDGE_PREMIUM:
        # Try NO side as fallback
        if no_edge >= config.min_edge:
            side = "no"
            edge = no_edge
            p_win = 1.0 - noaa_prob
            market_price = contract.no_price
        else:
            return None

    # ---- Minimum price filter (skip extreme prices) ----
    if market_price < config.min_market_price:
        return None

    # ---- Minimum edge filter ----
    if edge < config.min_edge:
        return None

    # ---- EV and position sizing ----
    ev = expected_value(p_win, market_price)

    suggested_amount = size_position(
        p_win=p_win,
        market_price=market_price,
        bankroll=config.bankroll,
        method="fractional_kelly",
        kelly_multiplier=config.kelly_multiplier,
        min_ev=0.0,
    )

    # Cap at max allowable fraction of bankroll
    max_amount = config.max_position_fraction * config.bankroll
    suggested_amount = min(suggested_amount, max_amount)

    # ---- Notional exposure cap ----
    # Prevent penny-priced contracts from creating outsized notional exposure.
    # E.g., $10 at $0.03/share = 333 shares = $333 notional payout.
    MAX_NOTIONAL_RATIO = 5.0
    if market_price > 0:
        shares = suggested_amount / market_price
        notional = shares * 1.0  # max payout per share
        if notional > suggested_amount * MAX_NOTIONAL_RATIO:
            suggested_amount = market_price * (suggested_amount * MAX_NOTIONAL_RATIO) / 1.0
            suggested_amount = round(suggested_amount, 2)

    # Don't emit a signal for zero-size positions
    if suggested_amount <= 0:
        return None

    # ---- Confidence ----
    city_tier = CITY_TIERS.get(contract.city, "C")
    confidence = _classify_confidence(edge, city_tier, ensemble_std)

    return Signal(
        contract=contract,
        noaa_prob=noaa_prob,
        market_price=market_price,
        edge=round(edge, 4),
        side=side,
        ev=round(ev, 4),
        suggested_amount=round(suggested_amount, 2),
        city_tier=city_tier,
        confidence=confidence,
        ensemble_std=round(ensemble_std, 2) if ensemble_std is not None else None,
    )
```

**Confidence classifier** (`strategy.py:52-64`):

```python
def _classify_confidence(
    edge: float,
    city_tier: str,
    ensemble_std: float | None = None,
) -> str:
    """Assign confidence based on edge magnitude, tier, and ensemble agreement."""
    if ensemble_std is not None and ensemble_std > 5.0:
        return "low"  # too uncertain regardless of edge
    if edge >= 0.25 and city_tier in ("A", "B"):
        return "high"
    if edge >= 0.15:
        return "medium"
    return "low"
```

**Known inconsistency:** `_classify_confidence` still uses `ensemble_std > 5.0` to classify "low" confidence. But v3 removed the ensemble spread discount from position sizing (the old code that scaled positions by an "agreement factor" of 0.3-1.0 based on ensemble_std). So ensemble_std gates confidence classification but no longer affects sizing — these are out of sync.

**Position sizing** uses `simmer_sdk.sizing.size_position` and `simmer_sdk.sizing.expected_value`. The internals of these functions are not in this codebase; they are imported from the simmer-sdk package (v0.9.23).

**Depth constraints** (`strategy.py:197-259`):

```python
def apply_depth_constraints(signal: Signal) -> Signal | None:
    """Enrich a signal with orderbook depth data and cap position size.

    Fetches the orderbook for the signal's contract (requires a token ID),
    calculates max safe bet, effective fill price, and slippage.  Caps
    ``suggested_amount`` at the orderbook-determined max.  Returns None
    if the signal is un-tradeable (no token ID, insufficient depth, or
    slippage eats more than 50 % of edge).
    """
    contract = signal.contract
    token_id = contract.yes_token_id if signal.side == "yes" else contract.no_token_id

    if not token_id:
        logger.debug("No token ID for %s side=%s -- skipping depth check", contract.market_id, signal.side)
        return signal  # pass through un-enriched; we can still paper-trade via simmer

    book_side = "buy_yes" if signal.side == "yes" else "buy_no"

    try:
        book = fetch_orderbook(token_id)
    except RuntimeError as exc:
        logger.warning("Orderbook fetch failed for %s: %s", token_id[:20], exc)
        return signal

    # Total book depth
    depth_info = calculate_depth(book, book_side, price_limit=signal.market_price + 0.10)
    signal.depth_available = round(depth_info.total_usd, 2)

    # Max safe bet (75% of available liquidity below our price limit)
    safe = max_safe_bet(book, book_side, price_limit=signal.market_price + 0.05)
    signal.max_fillable = safe

    if safe <= 0:
        logger.info("No fillable depth for %s %s -- dropping signal", contract.city, contract.market_id[:12])
        return None

    # Cap suggested amount at book depth
    original_amount = signal.suggested_amount
    signal.suggested_amount = min(signal.suggested_amount, safe)

    # Effective fill price for the (possibly capped) amount
    eff = effective_fill_price(book, book_side, signal.suggested_amount)
    signal.effective_price = eff

    if eff is not None and depth_info.best_price > 0:
        signal.slippage = round(eff - depth_info.best_price, 6)

        # Slippage guard: reject if slippage eats too much of the edge
        if signal.edge > 0 and signal.slippage / signal.edge > _MAX_SLIPPAGE_EDGE_RATIO:
            logger.info(
                "Slippage %.4f eats %.0f%% of edge %.4f for %s -- dropping",
                signal.slippage, 100 * signal.slippage / signal.edge,
                signal.edge, contract.city,
            )
            return None

    if signal.suggested_amount < original_amount:
        logger.info(
            "Capped %s from $%.2f to $%.2f (book depth $%.2f)",
            contract.city, original_amount, signal.suggested_amount, safe,
        )

    return signal
```

**Known issue:** When `token_id` is empty (no token ID available), `apply_depth_constraints` returns the signal un-enriched with `depth_available=None`, `effective_price=None`, etc. The signal passes through to paper trading with no depth validation. This only happens on the simmer-sdk path (CLOB path always has token IDs).

**Known issue:** `book_side` is always set to `"buy_yes"` or `"buy_no"`, and `calculate_depth` always reads the `"asks"` side of the orderbook regardless of which `side` parameter is passed. The `side` parameter is accepted but has no effect on which levels are read — both `"buy_yes"` and `"buy_no"` walk the asks. See `depth.py:139-141`:

```python
    # For buying: we consume asks (sorted lowest-first by the API)
    raw_levels = orderbook.get("asks", [])
    levels = _parse_levels(raw_levels)
```

**Ranking** (`strategy.py:267-271`) — drops "low" confidence signals, sorts by confidence tier then edge descending:

```python
def rank_signals(signals: list[Signal]) -> list[Signal]:
    """Sort signals by confidence then edge, dropping low-confidence entries."""
    filtered = [s for s in signals if s.confidence != "low"]
    filtered.sort(key=lambda s: (_CONFIDENCE_ORDER[s.confidence], -s.edge))
    return filtered
```

---

## 6. Execution and P&L

**Paper trading** goes through `simmer_sdk.SimmerClient.trade()` (`main.py:156-187`):

```python
    for signal in ranked:
        logger.info(
            "Placing %s %s on %s (%s %.0f°F %s) -- $%.2f",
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
            else:
                logger.warning("  -> Trade failed: %s", result.error or result.skip_reason)
        except Exception:
            logger.exception("  -> Trade exception for %s", signal.contract.market_id)
```

**Live trading** is double-gated: requires both `MODE=live` env var AND `--confirm-live` CLI flag (`main.py:141-146`):

```python
    if config.mode == "live" and not confirmed_live:
        logger.error(
            "MODE=live requires --confirm-live flag to execute real trades. "
            "This is a safety check to prevent accidental live trading."
        )
        sys.exit(1)
```

**P&L calculation** in scoring (`backtest.py:310-349`):

```python
TAKER_FEE = 0.02  # Polymarket taker fee (2%)

    for trade in trades:
        key = (trade["city"], trade["target_date"])
        outcome = outcomes_by_key.get(key)
        if not outcome:
            continue

        actual_f = outcome["actual_high_f"]
        fill_price = trade.get("effective_price", trade["market_price"])
        position_usd = trade["position_usd"]

        if fill_price <= 0:
            continue

        won = _check_outcome(
            actual_f,
            trade["market_type"],
            trade["threshold_f"],
            trade["threshold_hi_f"],
            trade["side"],
        )

        shares = position_usd / fill_price
        fee = position_usd * TAKER_FEE
        if won:
            pnl = shares * (1.0 - fill_price) - fee
            wins += 1
        else:
            pnl = -position_usd - fee
            losses += 1

        total_pnl += pnl
        trade_pnls.append(pnl)
```

**Known issue:** The fee is only applied in `score_predictions()` (backtest scoring). The `trade()` path in `main.py` does not account for fees in its P&L logging or position sizing. If you go live, the Kelly sizing does not reduce position size to account for the 2% drag.

**Known issue:** `analyze.py:143-148` calculates P&L without any fee:

```python
        if won:
            trade_pnl = (position / fill_price) * (1.0 - fill_price)
            wins += 1
        else:
            trade_pnl = -position
            losses += 1
```

**Known issue:** `daily_loss_limit = 0.15` (15% of bankroll) exists in `Config` with validation, but is never enforced. No code reads it after construction. There is no state tracking for daily P&L.

**v2 results (April 16-17, 16 city-days):**
- 36 paper trades (included duplicates), 26 unique after dedup
- Brier: 0.12 (trades), 0.15 (model)
- Gross P&L: +$329.93, but $337 was one Karachi trade ($10 bet on penny contract, YES at $0.03, created $333 notional)
- P&L excluding Karachi: -$7.24
- YES-side: 1W/9L (10% win rate)
- NO-side: 21W/5L (80.8%)
- Overall MAE: 2.9°F

---

## 7. State, Logging, and Tests

**State directory:** `state/` (gitignored). Four JSONL files, append-only.

| File | Records | Description |
|---|---|---|
| `forecast_snapshots.jsonl` | 149 | Ensemble mean/std per city-date at scan time |
| `predictions.jsonl` | 74 | All evaluated signals (one per contract with edge) |
| `paper_trades.jsonl` | 64 | Signals that passed depth check and ranking |
| `outcomes.jsonl` | 16 | Resolved actual temperatures from archive API |

Record counts as of 2026-04-20, after deduplication cleanup (removed 450 dup snapshots, 105 dup predictions, 87 dup trades).

**Deduplication** is in `run_backtest_scan` (`backtest.py:515-574`):

```python
def run_backtest_scan(signals: list, ranked: list) -> None:
    """Log predictions and paper trades from a completed scan.

    Called from main.py after scan() produces signals.
    Deduplicates by (market_id, target_date) to prevent double-logging
    when --backtest runs multiple times in one day.

    Args:
        signals: All signals (pre-depth-check) with noaa_prob set.
        ranked: Final fillable signals (post-depth-check, ranked).
    """
    # Load existing keys to deduplicate
    existing_preds = _load_jsonl(PREDICTIONS)
    existing_trades = _load_jsonl(PAPER_TRADES)
    seen_pred_keys: set[tuple[str, str]] = {
        (r["market_id"], r["target_date"]) for r in existing_preds
    }
    seen_trade_keys: set[tuple[str, str]] = {
        (r["market_id"], r["target_date"]) for r in existing_trades
    }

    # Log all evaluated signals as predictions (deduplicated)
    logged_preds = 0
    skipped_preds = 0
    for s in signals:
        key = (s.contract.market_id, s.contract.date)
        if key in seen_pred_keys:
            skipped_preds += 1
            continue
        log_prediction(
            city=s.contract.city,
            target_date=s.contract.date,
            market_type=s.contract.market_type,
            threshold_f=s.contract.threshold_f,
            threshold_hi_f=s.contract.threshold_hi_f,
            model_prob=s.noaa_prob,
            market_price=s.market_price,
            edge=s.edge,
            side=s.side,
            market_id=s.contract.market_id,
        )
        seen_pred_keys.add(key)
        logged_preds += 1

    # Log fillable signals as paper trades (deduplicated)
    logged_trades = 0
    skipped_trades = 0
    for s in ranked:
        key = (s.contract.market_id, s.contract.date)
        if key in seen_trade_keys:
            skipped_trades += 1
            continue
        log_paper_trade(s)
        seen_trade_keys.add(key)
        logged_trades += 1

    skipped_msg = ""
    if skipped_preds or skipped_trades:
        skipped_msg = f" (skipped {skipped_preds} dup preds, {skipped_trades} dup trades)"
    print(f"\n  Logged {logged_preds} predictions, {logged_trades} paper trades to state/{skipped_msg}")
```

**Known issue:** `log_forecast_snapshot` (`backtest.py:75-91`) has NO dedup check. It is called in the `backtest()` function in `main.py` for every contract, producing duplicate snapshots for the same city-date across multiple contracts that share a city. The dedup was only added to `run_backtest_scan` (predictions and trades), not to the snapshot logging that happens earlier in the `backtest()` flow.

```python
def log_forecast_snapshot(
    city: str,
    target_date: str,
    ensemble_mean: float,
    ensemble_std: float,
    member_count: int,
) -> None:
    """Log the ensemble forecast state for a city/date pair."""
    _append_jsonl(FORECAST_SNAPSHOTS, {
        "ts": _ts(),
        "city": city,
        "target_date": target_date,
        "ensemble_mean": round(ensemble_mean, 1),
        "ensemble_std": round(ensemble_std, 1),
        "member_count": member_count,
        "unit": "fahrenheit",
    })
```

**Outcome resolution** (`backtest.py:214-263`) — fetches actual temperature from Open-Meteo Archive API for each (city, date) pair that appears in predictions but hasn't been resolved. Only resolves dates that have passed (with a 1-day buffer for archive lag).

**Scoring** (`backtest.py:274-507`) computes:
- Trade-level Brier score
- Model-level Brier score (all predictions, not just trades)
- Market Brier score (how well do market prices predict outcomes)
- Model vs market alpha test
- Per-side breakdown (YES vs NO)
- Per-type breakdown (range vs exact vs exceedance)
- Per-city forecast bias (ensemble_mean vs actual)
- P&L excluding best trade
- P&L consistency ratio (mean/std)
- Calibration bins (10% buckets)
- Unique city-date count

**Tests:** There are no test files in the project. `pytest` is in `requirements.txt` but there are zero test files.

---

## 8. What Has and Hasn't Been Tested

### Tested (by running the system):
- CLOB market discovery: confirmed to find and parse exceedance, range, and exact contracts across ~25 pages
- Ensemble fetch: confirmed 31 members returned for all 34 cities
- Probability calculation: verified `compute_range_prob_smoothed` returns ~13% for P(84-85|mean=86) with sigma=2.5 (was ~39% with sigma=0.8)
- Outcome resolution: 16 city-days resolved for April 16-17 via archive API
- Scoring: full report generated with per-side, per-type breakdowns
- Dedup: confirmed duplicate prevention works (re-running `--backtest` skips already-logged records)
- Cron: fixed `source` bashism; confirmed absolute python path works

### Not tested:
- **No unit tests exist.** Zero test files. No tests for probability functions, edge calculation, scoring, or parsing.
- **Live trading path never executed.** The `client.trade()` call exists but has only been used in paper/sim mode.
- **Gamma API path is broken.** `fetch_token_ids` exists but Gamma doesn't index weather markets — this entire code path is dead for the current use case.
- **Simmer-sdk discovery path:** Untested recently. The CLOB path is always used instead.
- **Kelly sizing internals:** `simmer_sdk.sizing.size_position` is a black box — we don't know the exact Kelly formula it uses.
- **Notional cap math:** The notional exposure cap formula was implemented but never verified against real penny-contract scenarios with the new code.
- **Per-city bias effectiveness:** Bias corrections were deployed on April 20. No data exists yet to measure whether they improve or degrade accuracy.
- **Correlation handling:** Multiple trades on the same city-date are correlated (one temperature reading determines all), but position sizing does not account for this. No aggregate exposure limit per city-date exists.
- **v3 model overall:** Model v3 was deployed 2026-04-20. No resolved outcomes exist under v3 yet. All historical results are v2.

---

## 9. File Tree

```
.
./analyze.py
./backtest.py
./CLAUDE.md
./config.py
./depth.py
./logs/
./logs/daily_backtest.log
./main.py
./noaa.py
./requirements.txt
./scanner.py
./state/
./state/forecast_snapshots.jsonl    (149 records, 26KB)
./state/outcomes.jsonl              (16 records, 2.3KB)
./state/paper_trades.jsonl          (64 records, 28KB)
./state/predictions.jsonl           (74 records, 23KB)
./strategy.py
./.env                              (gitignored)
./.env.template
./.gitignore
```

**Line counts:**

| File | Lines |
|---|---|
| `scanner.py` | 806 |
| `backtest.py` | 591 |
| `analyze.py` | 449 |
| `strategy.py` | 336 |
| `main.py` | 321 |
| `depth.py` | 315 |
| `noaa.py` | 258 |
| `config.py` | 201 |
| **Total** | **3,277** |

No test files. No CI configuration. No Dockerfile. No type-checking config (mypy/pyright).

**Cron schedule** (from crontab):

```
# Weather paper trading daemon - scan every 6 hours
0 */6 * * * cd ~/Downloads/Arbit\ Live && .venv/bin/python -m scanner.weather_paper_daemon --same-day --days 1 >> scanner/state/daemon.log 2>&1

# WeatherArb v3 daily backtest -- morning (10:00 AM) and afternoon (6:00 PM)
0 10 * * * cd /Users/swadesh/coding/WeatherArb && /Users/swadesh/coding/WeatherArb/.venv/bin/python main.py --backtest --clob >> /Users/swadesh/coding/WeatherArb/logs/daily_backtest.log 2>&1
0 18 * * * cd /Users/swadesh/coding/WeatherArb && /Users/swadesh/coding/WeatherArb/.venv/bin/python main.py --backtest --clob >> /Users/swadesh/coding/WeatherArb/logs/daily_backtest.log 2>&1
```

Note: The first cron entry is for a separate project (`Arbit Live`), not WeatherArb.

---

## 10. Config File

Full `config.py` (201 lines):

```python
"""Configuration for the WeatherArb bot.

All settings are loaded from environment variables with sensible defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# City coordinates for NOAA forecast lookups (lat, lon)
# ---------------------------------------------------------------------------
CITY_COORDS: dict[str, tuple[float, float]] = {
    # US cities
    "NYC":           (40.7128, -74.0060),
    "Miami":         (25.7617, -80.1918),
    "LA":            (34.0522, -118.2437),
    "Chicago":       (41.8781, -87.6298),
    "Denver":        (39.7392, -104.9903),
    "Atlanta":       (33.7490, -84.3880),
    "Dallas":        (32.7767, -96.7970),
    "Phoenix":       (33.4484, -112.0740),
    "Seattle":       (47.6062, -122.3321),
    "Houston":       (29.7604, -95.3698),
    "San Francisco": (37.7749, -122.4194),
    "Boston":        (42.3601, -71.0589),
    "Austin":        (30.2672, -97.7431),
    # International cities
    "Auckland":      (-36.8485, 174.7633),
    "Beijing":       (39.9042, 116.4074),
    "Busan":         (35.1796, 129.0756),
    "Chengdu":       (30.5728, 104.0668),
    "Chongqing":     (29.4316, 106.9123),
    "Guangzhou":     (23.1291, 113.2644),
    "Hong Kong":     (22.3193, 114.1694),
    "Jakarta":       (-6.2088, 106.8456),
    "Karachi":       (24.8607, 67.0011),
    "Kuala Lumpur":  (3.1390, 101.6869),
    "London":        (51.5074, -0.1278),
    "Lucknow":       (26.8467, 80.9462),
    "Manila":        (14.5995, 120.9842),
    "Paris":         (48.8566, 2.3522),
    "Seoul":         (37.5665, 126.9780),
    "Shanghai":      (31.2304, 121.4737),
    "Shenzhen":      (22.5431, 114.0579),
    "Singapore":     (1.3521, 103.8198),
    "Taipei":        (25.0330, 121.5654),
    "Tokyo":         (35.6762, 139.6503),
    "Toronto":       (43.6532, -79.3832),
    "Wuhan":         (30.5928, 114.3055),
}

# ---------------------------------------------------------------------------
# Tier classification by forecast reliability
#   A = coastal / tropical  (most predictable)
#   B = mid-latitude
#   C = plains / mountain   (least predictable)
# ---------------------------------------------------------------------------
CITY_TIERS: dict[str, str] = {
    # US cities
    "NYC":           "A",
    "Miami":         "A",
    "LA":            "A",
    "Chicago":       "B",
    "Denver":        "C",
    "Atlanta":       "B",
    "Dallas":        "C",
    "Phoenix":       "C",
    "Seattle":       "A",
    "Houston":       "A",
    "San Francisco": "A",
    "Boston":        "A",
    "Austin":        "C",
    # International cities
    "Auckland":      "A",
    "Beijing":       "C",
    "Busan":         "A",
    "Chengdu":       "C",
    "Chongqing":     "C",
    "Guangzhou":     "A",
    "Hong Kong":     "A",
    "Jakarta":       "A",
    "Karachi":       "A",
    "Kuala Lumpur":  "A",
    "London":        "B",
    "Lucknow":       "C",
    "Manila":        "A",
    "Paris":         "B",
    "Seoul":         "B",
    "Shanghai":      "B",
    "Shenzhen":      "A",
    "Singapore":     "A",
    "Taipei":        "B",
    "Tokyo":         "A",
    "Toronto":       "B",
    "Wuhan":         "B",
}


# ---------------------------------------------------------------------------
# Per-city forecast bias corrections (°F)
#   Positive = model runs hot (subtract from forecast members)
#   Negative = model runs cold (add to forecast members)
#   Seeded from April 16-17 actuals, damped 50% from raw observed errors.
#   Cities without data default to 0.0 at lookup time.
# ---------------------------------------------------------------------------
CITY_BIAS_F: dict[str, float] = {
    # Model runs cold (underpredicts actual high)
    "NYC":           -3.0,
    "LA":            -3.2,
    "Denver":        -1.8,
    "San Francisco": -1.4,
    "Paris":         -0.7,
    "Seoul":         -1.3,
    "Miami":         -0.8,
    "Chicago":       -0.5,
    "Toronto":       -0.3,
    "Atlanta":       -0.2,
    # Model runs hot (overpredicts actual high)
    "Hong Kong":      1.6,
    "Houston":        1.9,
    "Karachi":        2.4,
    "Seattle":        1.1,
    "Dallas":         0.4,
}


@dataclass
class Config:
    """Runtime configuration loaded from environment variables."""

    simmer_api_key: str
    wallet_private_key: str = ""
    mode: str = "paper"                    # "paper" | "live"
    min_edge: float = 0.15                 # 15 cents
    min_volume: float = 10_000.0           # USD
    max_forecast_days: int = 2
    kelly_multiplier: float = 0.25
    max_position_fraction: float = 0.05
    daily_loss_limit: float = 0.15
    bankroll: float = 500.0
    venue: str = "sim"                     # "sim" | "polymarket" | "kalshi"
    warm_bias_f: float = 0.0               # ensemble bias correction (°F subtracted)
    min_market_price: float = 0.08         # skip contracts priced below this

    def __repr__(self) -> str:
        return (
            f"Config(mode={self.mode!r}, venue={self.venue!r}, "
            f"bankroll={self.bankroll}, min_edge={self.min_edge}, "
            f"simmer_api_key='***', wallet_private_key='***')"
        )

    def __post_init__(self) -> None:
        """Validate configuration bounds."""
        if self.bankroll <= 0:
            raise ValueError(f"bankroll must be positive, got {self.bankroll}")
        if not 0 < self.kelly_multiplier <= 1.0:
            raise ValueError(f"kelly_multiplier must be in (0, 1], got {self.kelly_multiplier}")
        if not 0 < self.max_position_fraction <= 1.0:
            raise ValueError(f"max_position_fraction must be in (0, 1], got {self.max_position_fraction}")
        if self.min_edge < 0:
            raise ValueError(f"min_edge must be non-negative, got {self.min_edge}")
        if not 0 < self.daily_loss_limit <= 1.0:
            raise ValueError(f"daily_loss_limit must be in (0, 1], got {self.daily_loss_limit}")
        if self.mode not in ("paper", "live"):
            raise ValueError(f"mode must be 'paper' or 'live', got {self.mode!r}")
        if self.venue not in ("sim", "polymarket", "kalshi"):
            raise ValueError(f"venue must be 'sim', 'polymarket', or 'kalshi', got {self.venue!r}")
        if not -10 <= self.warm_bias_f <= 10:
            raise ValueError(f"warm_bias_f must be in [-10, 10], got {self.warm_bias_f}")
        if not 0 < self.min_market_price <= 1.0:
            raise ValueError(f"min_market_price must be in (0, 1], got {self.min_market_price}")

    @classmethod
    def from_env(cls) -> Config:
        """Load a `.env` file (if present) and build a Config from env vars."""
        load_dotenv()

        api_key = os.getenv("SIMMER_API_KEY", "")
        if not api_key:
            raise ValueError("SIMMER_API_KEY environment variable is required")

        return cls(
            simmer_api_key=api_key,
            wallet_private_key=os.getenv("WALLET_PRIVATE_KEY", ""),
            mode=os.getenv("MODE", "paper"),
            min_edge=float(os.getenv("MIN_EDGE", "0.15")),
            min_volume=float(os.getenv("MIN_VOLUME", "10000")),
            max_forecast_days=int(os.getenv("MAX_FORECAST_DAYS", "2")),
            kelly_multiplier=float(os.getenv("KELLY_MULTIPLIER", "0.25")),
            max_position_fraction=float(os.getenv("MAX_POSITION_FRACTION", "0.05")),
            daily_loss_limit=float(os.getenv("DAILY_LOSS_LIMIT", "0.15")),
            bankroll=float(os.getenv("BANKROLL", "500")),
            venue=os.getenv("VENUE", "sim"),
            warm_bias_f=float(os.getenv("WARM_BIAS_F", "0.0")),
            min_market_price=float(os.getenv("MIN_MARKET_PRICE", "0.08")),
        )
```

`.env.template`:

```
# WeatherArb Configuration
# Copy this to .env and fill in your values

# Simmer SDK (get from simmer.markets/dashboard)
SIMMER_API_KEY=your-api-key-here

# Polymarket wallet (for live trading via simmer)
WALLET_PRIVATE_KEY=your-private-key-here

# Venue: sim | polymarket | kalshi
VENUE=sim

# Strategy Parameters
MIN_EDGE=0.15
MIN_VOLUME=10000
MAX_FORECAST_DAYS=2
KELLY_MULTIPLIER=0.25
MAX_POSITION_FRACTION=0.05
DAILY_LOSS_LIMIT=0.15
BANKROLL=500

# Mode: paper | live
MODE=paper
```

**Dead config fields:**
- `warm_bias_f`: Default 0.0, loadable from `WARM_BIAS_F` env var. Was the global bias correction before per-city bias was added. `main.py` no longer reads it (uses `CITY_BIAS_F.get(city, 0.0)` instead). `analyze.py` still reads it. Validated in `__post_init__` but serves no purpose in the main pipeline.
- `daily_loss_limit`: Validated in `__post_init__` but never enforced. No code tracks daily P&L.

**Dependencies** (`requirements.txt`, 49 packages):
- `simmer-sdk==0.9.23` — market discovery, position sizing, trade execution
- `httpx==0.28.1` — HTTP client for all API calls
- `python-dotenv==1.2.2` — env var loading
- `pytest==9.0.3` — installed but no tests exist
- `py_clob_client==0.34.6` — Polymarket CLOB client (transitive dep, not directly imported)
- Python 3.14, venv at `.venv/`
