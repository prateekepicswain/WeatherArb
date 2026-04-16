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
