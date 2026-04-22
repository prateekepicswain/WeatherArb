"""Configuration for the WeatherArb bot.

All settings are loaded from environment variables with sensible defaults.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Airport coordinates for forecast lookups (lat, lon)
# Polymarket resolves weather markets using Weather Underground data at
# specific airport stations (ICAO codes). We forecast at these same points
# to eliminate city-center vs. airport measurement bias.
# ---------------------------------------------------------------------------
CITY_COORDS: dict[str, tuple[float, float]] = {
    # US cities (airport coordinates)
    "NYC":           (40.7772, -73.8726),   # KLGA
    "Miami":         (25.7959, -80.2870),   # KMIA
    "LA":            (33.9425, -118.4081),   # KLAX
    "Chicago":       (41.9742, -87.9073),   # KORD
    "Denver":        (39.8561, -104.6737),  # KDEN
    "Atlanta":       (33.6407, -84.4277),   # KATL
    "Dallas":        (32.8471, -96.8518),   # KDAL
    "Phoenix":       (33.4373, -112.0078),  # KPHX
    "Seattle":       (47.4502, -122.3088),  # KSEA
    "Houston":       (29.6454, -95.2789),   # KHOU
    "San Francisco": (37.6213, -122.3790),  # KSFO
    "Boston":        (42.3656, -71.0096),   # KBOS
    "Austin":        (30.1975, -97.6664),   # KAUS
    # International cities (airport coordinates)
    "Auckland":      (-37.0082, 174.7850),  # NZAA
    "Beijing":       (40.0799, 116.6031),   # ZBAA
    "Busan":         (35.1795, 128.9382),   # RKPK
    "Chengdu":       (30.5785, 103.9471),   # ZUUU
    "Chongqing":     (29.7192, 106.6417),   # ZUCK
    "Guangzhou":     (23.3925, 113.2988),   # ZGGG
    "Hong Kong":     (22.3080, 113.9185),   # VHHH
    "Jakarta":       (-6.1256, 106.6558),   # WIHH
    "Karachi":       (24.9065, 67.1609),    # OPKC
    "Kuala Lumpur":  (2.7456, 101.7099),    # WMKK
    "London":        (51.5053, 0.0553),     # EGLC City Airport (Polymarket resolution station)
    "Lucknow":       (26.7606, 80.8893),    # VILK
    "Manila":        (14.5086, 121.0198),   # RPLL
    "Paris":         (48.9694, 2.4414),     # LFPB Le Bourget (Polymarket resolution station)
    "Seoul":         (37.4602, 126.4407),   # RKSI
    "Shanghai":      (31.1443, 121.8052),   # ZSPD
    "Shenzhen":      (22.6393, 113.8107),   # ZGSZ
    "Singapore":     (1.3502, 103.9940),    # WSSS
    "Taipei":        (25.0697, 121.5525),   # RCSS
    "Tokyo":         (35.5494, 139.7798),   # RJTT
    "Toronto":       (43.6772, -79.6306),   # CYYZ
    "Wuhan":         (30.7838, 114.2081),   # ZHHH
}

# ---------------------------------------------------------------------------
# ICAO airport station codes (maps to Weather Underground resolution source)
# ---------------------------------------------------------------------------
CITY_ICAO: dict[str, str] = {
    # US cities
    "NYC":           "KLGA",
    "Miami":         "KMIA",
    "LA":            "KLAX",
    "Chicago":       "KORD",
    "Denver":        "KDEN",
    "Atlanta":       "KATL",
    "Dallas":        "KDAL",
    "Phoenix":       "KPHX",
    "Seattle":       "KSEA",
    "Houston":       "KHOU",
    "San Francisco": "KSFO",
    "Boston":        "KBOS",
    "Austin":        "KAUS",
    # International cities
    "Auckland":      "NZAA",
    "Beijing":       "ZBAA",
    "Busan":         "RKPK",
    "Chengdu":       "ZUUU",
    "Chongqing":     "ZUCK",
    "Guangzhou":     "ZGGG",
    "Hong Kong":     "VHHH",    # TODO: verify — Polymarket may use HKO King's Park
    "Jakarta":       "WIHH",
    "Karachi":       "OPKC",    # TODO: verify — Polymarket may use OPMR Masroor Airbase
    "Kuala Lumpur":  "WMKK",
    "London":        "EGLC",    # City Airport (was EGLL Heathrow — wrong station)
    "Lucknow":       "VILK",
    "Manila":        "RPLL",
    "Paris":         "LFPB",    # Le Bourget (was LFPG CDG — wrong station)
    "Seoul":         "RKSI",
    "Shanghai":      "ZSPD",
    "Shenzhen":      "ZGSZ",
    "Singapore":     "WSSS",
    "Taipei":        "RCSS",
    "Tokyo":         "RJTT",
    "Toronto":       "CYYZ",
    "Wuhan":         "ZHHH",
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
# ---------------------------------------------------------------------------
# MOS forecast configuration
#   MOS_SIGMA_F: uncertainty (°F) for MOS point forecasts (calibrate via mos_backtest.py)
#   INTL_SIGMA_FLOOR_F: minimum sigma for international (Open-Meteo ensemble) cities
# ---------------------------------------------------------------------------
MOS_SIGMA_F: float = 2.0
INTL_SIGMA_FLOOR_F: float = 5.0

CITY_BIAS_F: dict[str, float] = {
    # US cities: no bias — MOS already includes statistical bias correction.
    # International cities only (Open-Meteo ensemble still needs bias correction):
    "Paris":         -0.7,
    "Seoul":         -1.3,
    "Toronto":       -0.3,
    "Hong Kong":      1.6,
    "Karachi":        2.4,
    # v4: April 14-20 observations (damped ~50% from raw error)
    "Singapore":     -5.0,
    "Chengdu":       -3.0,
    "Beijing":       -2.0,
    "Taipei":         1.5,
    "Tokyo":         -1.0,
}

# ---------------------------------------------------------------------------
# Timezone mapping for METAR daily-high computation
#   Weather Underground (Polymarket's oracle) reports daily highs based on
#   the station's local calendar day. We need this to align METAR UTC
#   observations with the correct local date.
# ---------------------------------------------------------------------------
CITY_TIMEZONE: dict[str, str] = {
    # US cities
    "NYC":           "America/New_York",
    "Miami":         "America/New_York",
    "LA":            "America/Los_Angeles",
    "Chicago":       "America/Chicago",
    "Denver":        "America/Denver",
    "Atlanta":       "America/New_York",
    "Dallas":        "America/Chicago",
    "Phoenix":       "America/Phoenix",
    "Seattle":       "America/Los_Angeles",
    "Houston":       "America/Chicago",
    "San Francisco": "America/Los_Angeles",
    "Boston":        "America/New_York",
    "Austin":        "America/Chicago",
    # International cities
    "Auckland":      "Pacific/Auckland",
    "Beijing":       "Asia/Shanghai",
    "Busan":         "Asia/Seoul",
    "Chengdu":       "Asia/Shanghai",
    "Chongqing":     "Asia/Shanghai",
    "Guangzhou":     "Asia/Shanghai",
    "Hong Kong":     "Asia/Hong_Kong",
    "Jakarta":       "Asia/Jakarta",
    "Karachi":       "Asia/Karachi",
    "Kuala Lumpur":  "Asia/Kuala_Lumpur",
    "London":        "Europe/London",
    "Lucknow":       "Asia/Kolkata",
    "Manila":        "Asia/Manila",
    "Paris":         "Europe/Paris",
    "Seoul":         "Asia/Seoul",
    "Shanghai":      "Asia/Shanghai",
    "Shenzhen":      "Asia/Shanghai",
    "Singapore":     "Asia/Singapore",
    "Taipei":        "Asia/Taipei",
    "Tokyo":         "Asia/Tokyo",
    "Toronto":       "America/Toronto",
    "Wuhan":         "Asia/Shanghai",
}

# Minimum model probability used for edge calculation on exact bins.
# Calibration regression (n=89 exact trades) shows actual YES hit rate ~30%
# regardless of model assignment. Floor at 0.12 prevents inflated NO edges
# on near-zero model_prob predictions. Applied in edge calc only — raw model_prob
# is still logged separately for calibration tracking.
EXACT_PROB_FLOOR: float = 0.12

MODEL_VERSION: str = "v6"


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
    block_yes_side: bool = True            # block all YES-side trades (2W/11L all-time)
    max_city_date_exposure: float = 50.0   # max USD per city-date pair
    max_daily_exposure: float = 200.0      # max total USD deployed per target date
    use_flat_sizing: bool = True           # flat $N per trade instead of Kelly
    flat_size_usd: float = 15.0            # flat position size when use_flat_sizing=True
    block_intl_exact: bool = False         # block exact-bin trades for international cities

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
        if self.max_city_date_exposure <= 0:
            raise ValueError(f"max_city_date_exposure must be positive, got {self.max_city_date_exposure}")
        if self.max_daily_exposure <= 0:
            raise ValueError(f"max_daily_exposure must be positive, got {self.max_daily_exposure}")
        if self.flat_size_usd <= 0:
            raise ValueError(f"flat_size_usd must be positive, got {self.flat_size_usd}")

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
            block_yes_side=os.getenv("BLOCK_YES_SIDE", "true").lower() in ("true", "1", "yes"),
            max_city_date_exposure=float(os.getenv("MAX_CITY_DATE_EXPOSURE", "50.0")),
            max_daily_exposure=float(os.getenv("MAX_DAILY_EXPOSURE", "200.0")),
            use_flat_sizing=os.getenv("USE_FLAT_SIZING", "true").lower() in ("true", "1", "yes"),
            flat_size_usd=float(os.getenv("FLAT_SIZE_USD", "15.0")),
            block_intl_exact=os.getenv("BLOCK_INTL_EXACT", "false").lower() in ("true", "1", "yes"),
        )
