"""Fetch NOAA ensemble forecasts from Open-Meteo and compute exceedance probabilities.

Uses the GFS Ensemble API (31 members: control + member01-member30) to estimate
the probability that a city's max temperature will exceed a given threshold.
"""

from __future__ import annotations

import statistics
import time
from functools import lru_cache

import httpx

OPEN_METEO_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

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


def compute_range_prob_smoothed(members: list[float], lo: float, hi: float) -> float:
    """Gaussian approximation for range probability.

    Fits a normal distribution to ensemble members and integrates over [lo, hi).
    More stable than discrete member counting for narrow bands with 31 members.
    """
    if not members:
        return 0.0
    mu = statistics.mean(members)
    sigma = max(statistics.stdev(members) if len(members) > 1 else 1.0, 0.5)
    from math import erf, sqrt

    def norm_cdf(x: float) -> float:
        return 0.5 * (1 + erf((x - mu) / (sigma * sqrt(2))))

    return norm_cdf(hi) - norm_cdf(lo)


def get_ensemble_std(
    city: str,
    date: str,
    city_coords: dict[str, tuple[float, float]],
) -> float | None:
    """Get ensemble standard deviation for a city/date.

    Returns None if the date is not in the forecast range.
    Uses cached forecast data from prior get_forecast/estimate_probability calls.
    """
    forecasts = get_forecast(city, city_coords)
    for day in forecasts:
        if day["date"] == date:
            return day["std"]
    return None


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
        - "exceedance": P(temp >= threshold)  — discrete member counting
        - "range":      P(threshold <= temp < threshold_hi)  — Gaussian smoothed
        - "exact":      P(threshold <= temp < threshold_hi)  — Gaussian smoothed

    Applies configurable bias correction (subtracts ``bias_f`` from each member)
    before comparing against the threshold(s).  Default is 0.0 (no correction).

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
