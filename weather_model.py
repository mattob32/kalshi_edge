"""
Weather +EV Model

Uses GFS 31-member ensemble forecasts from Open-Meteo to estimate
true probabilities for Kalshi temperature markets, then compares
to market prices to find +EV opportunities.

The approach:
  1. Fetch all open Kalshi weather markets (KXHIGH series)
  2. Parse the temperature threshold from each market ticker
  3. Fetch GFS ensemble forecast for that city
  4. Count how many of the 31 ensemble members exceed each threshold
  5. That fraction = model probability
  6. Compare to Kalshi market price → flag +EV if edge > threshold

Kalshi weather markets settle against the NWS Daily Climate Report.
Open-Meteo GFS ensemble data is free, no API key needed.
"""
import re
import logging
from datetime import datetime, date, timedelta
from dataclasses import dataclass
from typing import Optional

import requests

from client import KalshiClient
from arb_detector import ArbDetector, EVOpportunity

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# City Configuration
# ──────────────────────────────────────────────
# Maps Kalshi series tickers to their NWS observation coordinates.
# These are the specific stations Kalshi uses for settlement.

@dataclass
class CityConfig:
    name: str
    series_ticker: str
    lat: float
    lon: float
    nws_station: str  # For reference — settlement source


CITIES = {
    "KXHIGHNY": CityConfig(
        name="New York City",
        series_ticker="KXHIGHNY",
        lat=40.7828,      # Central Park
        lon=-73.9653,
        nws_station="NYC/Central Park",
    ),
    "KXHIGHCHI": CityConfig(
        name="Chicago",
        series_ticker="KXHIGHCHI",
        lat=41.7868,      # Midway Airport
        lon=-87.7522,
        nws_station="Chicago/Midway",
    ),
    "KXHIGHMIA": CityConfig(
        name="Miami",
        series_ticker="KXHIGHMIA",
        lat=25.7933,      # Miami International Airport
        lon=-80.2906,
        nws_station="Miami/Intl Airport",
    ),
    "KXHIGHLAX": CityConfig(
        name="Los Angeles",
        series_ticker="KXHIGHLAX",
        lat=33.9425,      # LAX
        lon=-118.4081,
        nws_station="Los Angeles/LAX",
    ),
    "KXHIGHDEN": CityConfig(
        name="Denver",
        series_ticker="KXHIGHDEN",
        lat=39.8561,      # Denver Intl Airport
        lon=-104.6737,
        nws_station="Denver/DIA",
    ),
    "KXHIGHAUS": CityConfig(
        name="Austin",
        series_ticker="KXHIGHAUS",
        lat=30.1945,      # Austin-Bergstrom Airport
        lon=-97.6699,
        nws_station="Austin/Bergstrom",
    ),
}


# ──────────────────────────────────────────────
# GFS Ensemble Forecast Fetcher
# ──────────────────────────────────────────────

class EnsembleForecast:
    """
    Fetches GFS 31-member ensemble temperature forecasts from Open-Meteo.

    Open-Meteo provides free weather data APIs. The ensemble endpoint
    returns forecasts from all 31 GFS ensemble members, which gives us
    a probability distribution over temperature outcomes.
    """

    BASE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"

    def fetch_high_temps(
        self,
        lat: float,
        lon: float,
        target_date: Optional[date] = None,
    ) -> list[float]:
        """
        Fetch the forecasted daily high temperature from all 31 GFS
        ensemble members for a given location and date.

        Returns a list of 31 temperature values in Fahrenheit.
        """
        if target_date is None:
            target_date = date.today()

        params = {
            "latitude": lat,
            "longitude": lon,
            "daily": "temperature_2m_max",
            "temperature_unit": "fahrenheit",
            "models": "gfs_seamless",
            "start_date": target_date.isoformat(),
            "end_date": target_date.isoformat(),
        }

        try:
            resp = requests.get(self.BASE_URL, params=params, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.error(f"Open-Meteo API error: {e}")
            return []

        # The response contains daily max temps for each ensemble member.
        # Members are in keys like "temperature_2m_max_member01", etc.
        daily = data.get("daily", {})
        temps = []

        # The "temperature_2m_max" key has the control run
        control = daily.get("temperature_2m_max")
        if control and len(control) > 0 and control[0] is not None:
            temps.append(float(control[0]))

        # Members 01-30
        for i in range(1, 31):
            key = f"temperature_2m_max_member{i:02d}"
            vals = daily.get(key, [])
            if vals and len(vals) > 0 and vals[0] is not None:
                temps.append(float(vals[0]))

        logger.debug(
            f"Ensemble forecast for ({lat}, {lon}) on {target_date}: "
            f"{len(temps)} members, range {min(temps):.0f}-{max(temps):.0f}°F"
            if temps else f"No data for ({lat}, {lon})"
        )

        return temps

    def probability_above(self, temps: list[float], threshold: float) -> float:
        """
        What fraction of ensemble members forecast a high ABOVE the threshold?

        For Kalshi markets like "Will the high be 75° or above?",
        this gives the model probability of YES.
        """
        if not temps:
            return 0.5  # No data → no edge → 50/50
        count = sum(1 for t in temps if t >= threshold)
        return count / len(temps)

    def probability_in_range(
        self,
        temps: list[float],
        low: float,
        high: float,
    ) -> float:
        """
        What fraction of ensemble members forecast a high in [low, high)?

        For Kalshi bracket markets like "High will be 72-74°F".
        """
        if not temps:
            return 0.5
        count = sum(1 for t in temps if low <= t < high)
        return count / len(temps)


# ──────────────────────────────────────────────
# Market Ticker Parser
# ──────────────────────────────────────────────

def parse_weather_ticker(ticker: str) -> Optional[dict]:
    """
    Parse a Kalshi weather market ticker to extract city and threshold.

    Ticker formats:
      KXHIGHNY-25MAR23-T55   → NYC, threshold 55°F (above/below)
      KXHIGHNY-25MAR23-B55   → NYC, bracket starting at 55°F

    The market title usually contains the range, e.g. "55° to 57°F".
    """
    # Match pattern: KXHIGH{CITY}-{DATE}-T{TEMP} or -B{TEMP}
    match = re.match(
        r"(KXHIGH\w+)-(\d{2}\w{3}\d{2})-([TB])(\d+\.?\d*)",
        ticker,
    )
    if not match:
        return None

    series = match.group(1)
    date_str = match.group(2)
    threshold_type = match.group(3)  # T = threshold, B = bracket
    threshold_value = float(match.group(4))

    return {
        "series": series,
        "date_str": date_str,
        "threshold_type": threshold_type,
        "threshold": threshold_value,
    }


def parse_bracket_from_title(title: str) -> Optional[tuple[float, float]]:
    """
    Extract temperature range from market title.

    Examples:
      "55° to 57°F" → (55.0, 58.0)  (exclusive upper bound)
      "75° or above" → (75.0, 999.0)
      "Below 55°F" → (-999.0, 55.0)
    """
    # "X° to Y°"
    range_match = re.search(r"(\d+)°?\s*to\s*(\d+)°", title)
    if range_match:
        low = float(range_match.group(1))
        high = float(range_match.group(2)) + 1  # Kalshi uses inclusive ranges
        return (low, high)

    # "X° or above"
    above_match = re.search(r"(\d+)°?\s*or\s*above", title, re.IGNORECASE)
    if above_match:
        return (float(above_match.group(1)), 999.0)

    # "Below X°" or "Under X°"
    below_match = re.search(r"(?:below|under)\s*(\d+)°", title, re.IGNORECASE)
    if below_match:
        return (-999.0, float(below_match.group(1)))

    return None


# ──────────────────────────────────────────────
# Weather EV Scanner
# ──────────────────────────────────────────────

class WeatherEVScanner:
    """
    Scans Kalshi weather markets for +EV opportunities using
    GFS ensemble forecasts.
    """

    def __init__(
        self,
        client: KalshiClient,
        detector: ArbDetector,
        min_ev: float = 0.03,
    ):
        self.client = client
        self.detector = detector
        self.ensemble = EnsembleForecast()
        self.min_ev = min_ev
        self._ensemble_cache: dict[str, list[float]] = {}

    def _get_ensemble(self, city: CityConfig, target_date: date) -> list[float]:
        """Fetch ensemble with caching (one API call per city per date)."""
        cache_key = f"{city.series_ticker}:{target_date.isoformat()}"
        if cache_key not in self._ensemble_cache:
            temps = self.ensemble.fetch_high_temps(
                city.lat, city.lon, target_date
            )
            self._ensemble_cache[cache_key] = temps
            if temps:
                logger.info(
                    f"Ensemble for {city.name} on {target_date}: "
                    f"mean={sum(temps)/len(temps):.1f}°F, "
                    f"range={min(temps):.0f}-{max(temps):.0f}°F, "
                    f"spread={max(temps)-min(temps):.0f}°F"
                )
        return self._ensemble_cache[cache_key]

    def scan_city(self, series_ticker: str) -> list[EVOpportunity]:
        """Scan all open markets for a given weather series."""
        city = CITIES.get(series_ticker)
        if not city:
            logger.warning(f"Unknown series: {series_ticker}")
            return []

        logger.info(f"Scanning weather markets for {city.name} ({series_ticker})...")

        # Fetch all open markets for this series
        try:
            resp = self.client.get_markets(
                status="open", series_ticker=series_ticker, limit=100
            )
            markets = resp.get("markets", [])
        except Exception as e:
            logger.error(f"Failed to fetch markets for {series_ticker}: {e}")
            return []

        if not markets:
            logger.info(f"No open markets for {series_ticker}")
            return []

        opportunities = []

        # Group markets by event (date) to share ensemble fetches
        events: dict[str, list[dict]] = {}
        for m in markets:
            ev = m.get("event_ticker", "")
            events.setdefault(ev, []).append(m)

        for event_ticker, event_markets in events.items():
            # Parse the date from one of the market tickers
            sample = event_markets[0]
            parsed = parse_weather_ticker(sample.get("ticker", ""))

            # Try to figure out the target date
            target_date = date.today()  # Default to today
            if parsed:
                try:
                    # Date format: 25MAR23 → 2025-03-23
                    date_str = parsed["date_str"]
                    target_date = datetime.strptime(date_str, "%y%b%d").date()
                except ValueError:
                    pass

            # Fetch ensemble forecast (cached per city+date)
            temps = self._get_ensemble(city, target_date)
            if not temps:
                continue

            # Check each market in this event
            for market in event_markets:
                ticker = market.get("ticker", "")
                title = market.get("title", "")

                # Parse bracket from title
                bracket = parse_bracket_from_title(title)
                if not bracket:
                    logger.debug(f"Could not parse bracket from: {title}")
                    continue

                low, high = bracket

                # Calculate model probability
                if high >= 999:
                    # "X or above" market
                    model_prob = self.ensemble.probability_above(temps, low)
                elif low <= -999:
                    # "Below X" market
                    model_prob = 1.0 - self.ensemble.probability_above(temps, high)
                else:
                    # Bracket market "X to Y"
                    model_prob = self.ensemble.probability_in_range(temps, low, high)

                # Use the arb detector's EV scanner
                opp = self.detector.scan_ev(market, model_prob_yes=model_prob)
                if opp and opp.ev >= self.min_ev:
                    # Enrich with weather-specific context
                    opp.event_title = f"{city.name} High Temp — {title}"
                    logger.info(
                        f"  +EV: {title} | Model: {model_prob*100:.0f}% | "
                        f"Market: ${opp.market_price:.2f} | "
                        f"EV: ${opp.ev:.4f} ({opp.ev_pct})"
                    )
                    opportunities.append(opp)

        return opportunities

    def scan_all_cities(self) -> list[EVOpportunity]:
        """Scan all configured cities for weather +EV."""
        all_opps = []
        for series_ticker in CITIES:
            opps = self.scan_city(series_ticker)
            all_opps.extend(opps)

        logger.info(f"Weather scan complete: {len(all_opps)} +EV opportunities")
        return all_opps

    def clear_cache(self):
        """Clear the ensemble cache (call between scan cycles)."""
        self._ensemble_cache.clear()


# ──────────────────────────────────────────────
# Standalone runner
# ──────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    from config import KalshiConfig

    client = KalshiClient(KalshiConfig())
    detector = ArbDetector(client)
    scanner = WeatherEVScanner(client, detector, min_ev=0.02)

    print("\n⛅ Weather +EV Scanner")
    print("=" * 60)

    # Optionally scan a single city
    city = sys.argv[1] if len(sys.argv) > 1 else None

    if city:
        city_upper = f"KXHIGH{city.upper()}"
        if city_upper in CITIES:
            opps = scanner.scan_city(city_upper)
        else:
            print(f"Unknown city: {city}. Options: {list(CITIES.keys())}")
            sys.exit(1)
    else:
        opps = scanner.scan_all_cities()

    if opps:
        print(f"\n🎯 Found {len(opps)} +EV opportunities:\n")
        for o in opps:
            print(f"  {o.event_title}")
            print(f"    {o.side.upper()} @ ${o.market_price:.2f} | Model: {o.model_prob*100:.0f}% | EV: {o.ev_pct}")
            print()
    else:
        print("\n  No +EV weather opportunities found.\n")
