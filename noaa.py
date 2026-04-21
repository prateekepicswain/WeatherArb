"""Fetch weather forecasts and compute temperature probabilities.

Supports two forecast sources:
  - IEM MOS (GFS Model Output Statistics) for US cities (K-prefix ICAO)
    Point forecast calibrated to airport station — matches Polymarket's WU source.
  - Open-Meteo GFS Ensemble (31 members) for international cities
    Grid-interpolated forecast with Gaussian smoothing.

Also provides IEM METAR station observations for resolution verification
(same underlying data source as Weather Underground / Polymarket).
"""

from __future__ import annotations

import csv
import io
import logging
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from math import erf, sqrt
from zoneinfo import ZoneInfo

import httpx

from config import CITY_ICAO, CITY_TIMEZONE, INTL_SIGMA_FLOOR_F, MOS_SIGMA_F

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Gaussian probability helpers
# ---------------------------------------------------------------------------

OPEN_METEO_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"


def _norm_cdf(x: float, mu: float, sigma: float) -> float:
    """Standard normal CDF evaluated at x with given mean and sigma."""
    return 0.5 * (1 + erf((x - mu) / (sigma * sqrt(2))))


def prob_exceedance_gaussian(mu: float, sigma: float, threshold: float) -> float:
    """P(temp >= threshold) under Gaussian(mu, sigma)."""
    return 1.0 - _norm_cdf(threshold, mu, sigma)


def prob_range_gaussian(mu: float, sigma: float, lo: float, hi: float) -> float:
    """P(lo <= temp < hi) under Gaussian(mu, sigma)."""
    return _norm_cdf(hi, mu, sigma) - _norm_cdf(lo, mu, sigma)


# ---------------------------------------------------------------------------
# IEM MOS forecast fetcher
# ---------------------------------------------------------------------------

IEM_MOS_URL = "https://mesonet.agron.iastate.edu/api/1/mos.json"

# In-memory cache: icao -> (timestamp, result)
_mos_cache: dict[str, tuple[float, dict[str, float]]] = {}
_MOS_CACHE_TTL = 300  # 5 minutes


def fetch_mos_forecast(icao: str, runtime: str | None = None) -> dict[str, float]:
    """Fetch MOS daily high forecast for a US station.

    Args:
        icao:    ICAO station code (e.g. "KLGA").
        runtime: Optional ISO timestamp for historical run
                 (e.g. "2026-04-18T12:00:00Z"). Omit for latest.

    Returns:
        Dict mapping target date strings to forecast high temps in °F.
        E.g. {"2026-04-20": 51.0, "2026-04-21": 53.0}
    """
    cache_key = f"{icao}:{runtime or 'latest'}"
    now = time.monotonic()
    if cache_key in _mos_cache:
        cached_time, cached_result = _mos_cache[cache_key]
        if now - cached_time < _MOS_CACHE_TTL:
            return cached_result

    params: dict[str, str] = {"station": icao, "model": "GFS"}
    if runtime:
        params["runtime"] = runtime

    resp = httpx.get(IEM_MOS_URL, params=params, timeout=10.0)
    if resp.status_code != 200:
        raise RuntimeError(
            f"IEM MOS API returned {resp.status_code}: {resp.text[:200]}"
        )

    data = resp.json()
    rows = data.get("data", [])

    result: dict[str, float] = {}
    for row in rows:
        n_x = row.get("n_x")
        if n_x is None:
            continue

        ftime_utc = row.get("ftime_utc", "")
        if not ftime_utc:
            continue

        # Parse ftime_utc — MOS n_x at 00Z = daily MAX for the previous calendar day
        # n_x at 12Z = overnight MIN (we skip these — lower values)
        try:
            ft = datetime.fromisoformat(ftime_utc.replace("Z", "+00:00"))
        except ValueError:
            continue

        if ft.hour == 0:
            # 00Z: this is the daily HIGH for the previous calendar day
            temp_f = float(n_x)
            if temp_f < -60 or temp_f > 140:
                logger.warning("MOS %s: rejecting implausible temp %.1fF", icao, temp_f)
                continue
            target_date = (ft - timedelta(days=1)).strftime("%Y-%m-%d")
            result[target_date] = temp_f
        # Skip 12Z entries (overnight lows)

    _mos_cache[cache_key] = (now, result)
    logger.info("MOS %s: fetched %d daily highs %s", icao, len(result), list(result.keys()))
    return result


# ---------------------------------------------------------------------------
# IEM METAR station observations (actual daily highs)
# ---------------------------------------------------------------------------

IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"

_metar_cache: dict[tuple[str, str], tuple[float, float | None]] = {}
_METAR_CACHE_TTL = 3600  # 1 hour (observations don't change)
_metar_last_call: float = 0.0
_METAR_THROTTLE: float = 1.0  # minimum seconds between IEM requests


def fetch_metar_daily_high(
    icao: str,
    target_date: date,
    tz_name: str,
    timeout: float = 15.0,
) -> float | None:
    """Fetch observed daily max temperature from IEM ASOS/METAR data.

    Queries hourly tmpf observations, converts to local timezone, and
    returns max(tmpf) for the local calendar day. This matches how
    Weather Underground (Polymarket's oracle) computes daily highs.
    """
    global _metar_last_call

    cache_key = (icao, target_date.isoformat())
    now = time.monotonic()
    if cache_key in _metar_cache:
        cached_time, cached_result = _metar_cache[cache_key]
        if now - cached_time < _METAR_CACHE_TTL:
            return cached_result

    # Throttle requests to avoid 429
    elapsed = now - _metar_last_call
    if elapsed < _METAR_THROTTLE:
        time.sleep(_METAR_THROTTLE - elapsed)

    # Request a 2-day UTC window to cover any timezone's local calendar day
    utc_start = target_date - timedelta(days=1)
    utc_end = target_date + timedelta(days=1)

    params = {
        "station": icao,
        "data": "tmpf",
        "year1": utc_start.year,
        "month1": utc_start.month,
        "day1": utc_start.day,
        "year2": utc_end.year,
        "month2": utc_end.month,
        "day2": utc_end.day,
        "tz": "UTC",
        "format": "comma",
        "latlon": "no",
    }

    try:
        resp = httpx.get(IEM_ASOS_URL, params=params, timeout=timeout)
        _metar_last_call = time.monotonic()
    except (httpx.TimeoutException, httpx.ConnectError) as exc:
        logger.warning("METAR fetch failed for %s: %s", icao, exc)
        return None

    if resp.status_code != 200:
        logger.warning("METAR API returned %d for %s", resp.status_code, icao)
        return None

    tz = ZoneInfo(tz_name)
    temps: list[float] = []

    reader = csv.reader(io.StringIO(resp.text))
    for row in reader:
        if not row or row[0].startswith("#"):
            continue
        if row[0] == "station":
            continue
        try:
            utc_dt = datetime.strptime(row[1].strip(), "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone.utc
            )
            local_dt = utc_dt.astimezone(tz)
            if local_dt.date() != target_date:
                continue
            tmpf_str = row[2].strip()
            if tmpf_str == "M" or not tmpf_str:
                continue
            tmpf = float(tmpf_str)
            if -60 < tmpf < 150:
                temps.append(tmpf)
        except (ValueError, IndexError):
            continue

    if len(temps) < 4:
        logger.warning(
            "METAR %s %s: only %d observations (need ≥4), returning None",
            icao, target_date, len(temps),
        )
        _metar_cache[cache_key] = (time.monotonic(), None)
        return None

    result = max(temps)
    _metar_cache[cache_key] = (time.monotonic(), result)
    logger.info(
        "METAR %s %s: daily high %.1f°F from %d observations",
        icao, target_date, result, len(temps),
    )
    return result


# ---------------------------------------------------------------------------
# Open-Meteo ensemble (international cities)
# ---------------------------------------------------------------------------

# In-memory cache: (lat, lon) -> (timestamp, result)
_ensemble_cache: dict[tuple[float, float], tuple[float, dict]] = {}
_CACHE_TTL = 300  # 5 minutes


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


# ---------------------------------------------------------------------------
# Legacy discrete probability functions (kept for reference/fallback)
# ---------------------------------------------------------------------------


def compute_exceedance_prob(members: list[float], threshold: float) -> float:
    """Fraction of ensemble members that meet or exceed the threshold."""
    if not members:
        return 0.0
    count = sum(1 for v in members if v >= threshold)
    return count / len(members)


def compute_range_prob(members: list[float], lo: float, hi: float) -> float:
    """Fraction of ensemble members within [lo, hi)."""
    if not members:
        return 0.0
    count = sum(1 for v in members if lo <= v < hi)
    return count / len(members)


def compute_range_prob_smoothed(members: list[float], lo: float, hi: float) -> float:
    """Gaussian approximation for range probability (legacy, uses internal sigma)."""
    if not members:
        return 0.0
    mu = statistics.mean(members)
    sigma = max(
        statistics.stdev(members) if len(members) > 1 else 1.0,
        INTL_SIGMA_FLOOR_F,
    )
    return prob_range_gaussian(mu, sigma, lo, hi)


# ---------------------------------------------------------------------------
# Forecast accessors
# ---------------------------------------------------------------------------


def get_forecast(
    city: str,
    city_coords: dict[str, tuple[float, float]],
) -> list[dict]:
    """Fetch ensemble forecast for a city and return summary stats per day.

    Args:
        city:        City name (must be a key in city_coords).
        city_coords: Mapping of city name -> (lat, lon).

    Returns:
        List of dicts, one per forecast day:
            {"date": str, "mean": float, "min": float, "max": float,
             "std": float, "members": list[float]}
    """
    lat, lon = city_coords[city]
    raw = fetch_ensemble(lat, lon)

    forecasts: list[dict] = []
    for date, day_members in zip(raw["dates"], raw["members"]):
        forecasts.append({
            "date": date,
            "mean": round(statistics.mean(day_members), 1),
            "min": round(min(day_members), 1),
            "max": round(max(day_members), 1),
            "std": round(statistics.stdev(day_members), 1) if len(day_members) > 1 else 0.0,
            "members": day_members,
        })

    return forecasts


def get_forecast_sigma(
    city: str,
    date: str,
    city_coords: dict[str, tuple[float, float]],
) -> float | None:
    """Get forecast uncertainty (sigma) for a city/date.

    For US cities (MOS), returns the calibrated MOS_SIGMA_F constant.
    For international cities (ensemble), returns ensemble std with floor applied.

    Returns None if the date is not in the forecast range.
    """
    icao = CITY_ICAO.get(city)
    if icao and icao.startswith("K"):
        # MOS cities: fixed calibrated sigma
        # Verify date is available in MOS
        try:
            mos_data = fetch_mos_forecast(icao)
            if date in mos_data:
                return MOS_SIGMA_F
        except RuntimeError:
            pass
        return None

    # International cities: ensemble std with floor
    forecasts = get_forecast(city, city_coords)
    for day in forecasts:
        if day["date"] == date:
            return max(day["std"], INTL_SIGMA_FLOOR_F)
    return None


# Keep old name as alias for backwards compatibility during transition
def get_ensemble_std(
    city: str,
    date: str,
    city_coords: dict[str, tuple[float, float]],
) -> float | None:
    """Deprecated alias for get_forecast_sigma."""
    return get_forecast_sigma(city, date, city_coords)


# ---------------------------------------------------------------------------
# Main probability estimator
# ---------------------------------------------------------------------------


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

    Routes to IEM MOS for US cities (K-prefix ICAO) or Open-Meteo ensemble
    for international cities. Both paths produce Gaussian CDF probabilities.

    Supports three market types:
        - "exceedance": P(temp >= threshold)
        - "range":      P(threshold <= temp < threshold_hi)
        - "exact":      P(threshold <= temp < threshold_hi)

    For ensemble (international) cities, applies bias_f correction.
    For MOS (US) cities, bias_f is ignored (MOS is pre-calibrated).

    Args:
        city:         City name (must be a key in city_coords).
        date:         Target date string, e.g. "2026-04-17".
        threshold:    Temperature threshold in Fahrenheit (lower bound for range/exact).
        city_coords:  Mapping of city name -> (lat, lon).
        market_type:  One of "exceedance", "range", "exact". Defaults to "exceedance".
        threshold_hi: Upper bound in °F for range/exact markets (exclusive). Required
                      when market_type is "range" or "exact".
        bias_f:       Degrees F to subtract from each ensemble member before comparison.
                      Positive = correct for warm bias. Default 0.0 (no correction).
                      Ignored for MOS cities.

    Returns:
        Float between 0.0 and 1.0.

    Raises:
        ValueError: If the target date is not in the forecast range, or if
                    market_type is "range"/"exact" and threshold_hi is None.
    """
    if market_type in ("range", "exact") and threshold_hi is None:
        raise ValueError(
            f"threshold_hi is required for market_type='{market_type}'"
        )

    # Route: US cities use MOS, international use ensemble
    icao = CITY_ICAO.get(city)
    use_mos = icao is not None and icao.startswith("K")

    if use_mos:
        return _estimate_mos(icao, city, date, threshold, market_type, threshold_hi)
    else:
        return _estimate_ensemble(
            city, date, threshold, city_coords, market_type, threshold_hi, bias_f,
        )


def _estimate_mos(
    icao: str,
    city: str,
    date: str,
    threshold: float,
    market_type: str,
    threshold_hi: float | None,
) -> float:
    """MOS path: point forecast + calibrated sigma → Gaussian CDF."""
    mos_data = fetch_mos_forecast(icao)
    if date not in mos_data:
        available = list(mos_data.keys())
        raise ValueError(
            f"MOS forecast not available for {city} ({icao}) on {date}. "
            f"Available dates: {available}"
        )

    mu = mos_data[date]
    sigma = MOS_SIGMA_F

    logger.info(
        "MOS %s %s: mu=%.1f sigma=%.1f threshold=%.0f type=%s",
        city, date, mu, sigma, threshold, market_type,
    )

    if market_type == "exceedance":
        return prob_exceedance_gaussian(mu, sigma, threshold)
    elif market_type in ("range", "exact"):
        return prob_range_gaussian(mu, sigma, threshold, threshold_hi)  # type: ignore[arg-type]
    else:
        raise ValueError(f"Unknown market_type '{market_type}'")


def _estimate_ensemble(
    city: str,
    date: str,
    threshold: float,
    city_coords: dict[str, tuple[float, float]],
    market_type: str,
    threshold_hi: float | None,
    bias_f: float,
) -> float:
    """Ensemble path: 31 members → bias-corrected Gaussian CDF."""
    forecasts = get_forecast(city, city_coords)

    for day in forecasts:
        if day["date"] == date:
            corrected = [v - bias_f for v in day["members"]]
            mu = statistics.mean(corrected)
            sigma = max(
                statistics.stdev(corrected) if len(corrected) > 1 else 1.0,
                INTL_SIGMA_FLOOR_F,
            )

            if market_type == "exceedance":
                return prob_exceedance_gaussian(mu, sigma, threshold)
            elif market_type in ("range", "exact"):
                return prob_range_gaussian(mu, sigma, threshold, threshold_hi)  # type: ignore[arg-type]
            else:
                raise ValueError(f"Unknown market_type '{market_type}'")

    available = [d["date"] for d in forecasts]
    raise ValueError(
        f"Date {date} not in forecast range for {city}. "
        f"Available dates: {available}"
    )
