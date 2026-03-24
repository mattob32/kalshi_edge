"""
Golf Model: DataGolf + Kalshi +EV Scanner

Compares DataGolf pre-tournament probabilities against Kalshi market prices
to find +EV betting opportunities on PGA Tour events.

Usage:
    python golf_model.py              # scan all market types, min edge 3%
    python golf_model.py 0.05         # custom min edge (5%)
    python golf_model.py 0.03 top_10  # specific market type only
"""
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Optional

import requests

from client import KalshiClient

logger = logging.getLogger(__name__)

DATAGOLF_BASE = "https://feeds.datagolf.com"

# Kalshi series tickers mapped to DataGolf probability fields
GOLF_SERIES = {
    "top_5":    "KXPGATOP5",
    "top_10":   "KXPGATOP10",
    "top_20":   "KXPGATOP20",
    "make_cut": "KXPGAMAKECUT",
}


@dataclass
class GolfEVOpportunity:
    player_name: str
    market_type: str
    event_name: str
    kalshi_ticker: str
    side: str                   # "yes" or "no"
    kalshi_price: float         # price to buy (ask)
    kalshi_implied_prob: float
    dg_prob: float              # DataGolf probability
    edge: float                 # dg_prob - kalshi_implied_prob

    @property
    def edge_pct(self) -> str:
        return f"{self.edge * 100:.1f}%"

    @property
    def ev(self) -> float:
        """Expected value per $1 wagered."""
        return round(self.dg_prob / self.kalshi_price - 1, 4)


class DataGolfClient:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.session = requests.Session()

    def get_pre_tournament_predictions(self, tour: str = "pga") -> dict:
        """Fetch pre-tournament win/top-X/make-cut probabilities."""
        resp = self.session.get(
            f"{DATAGOLF_BASE}/preds/pre-tournament",
            params={
                "tour": tour,
                "odds_format": "percent",
                "file_format": "json",
                "key": self.api_key,
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def get_player_probs(self, tour: str = "pga") -> tuple[str, dict]:
        """
        Returns (event_name, {normalized_name: {win, top_5, top_10, top_20, make_cut}})
        Player names normalized to lowercase "first last".
        """
        data = self.get_pre_tournament_predictions(tour)
        event_name = data.get("event_name", "Unknown Event")
        players = data.get("baseline_history_fit") or data.get("baseline", [])

        result = {}
        for p in players:
            raw_name = p.get("player_name", "")
            normalized = _normalize_dg_name(raw_name)
            result[normalized] = {
                "win":      p.get("win", 0),
                "top_5":    p.get("top_5", 0),
                "top_10":   p.get("top_10", 0),
                "top_20":   p.get("top_20", 0),
                "make_cut": p.get("make_cut", 0),
                "raw_name": raw_name,
            }

        return event_name, result


def _normalize_dg_name(name: str) -> str:
    """Convert 'Last, First' to lowercase 'first last'."""
    if "," in name:
        last, first = name.split(",", 1)
        return f"{first.strip()} {last.strip()}".lower()
    return name.strip().lower()


def _extract_player_from_title(title: str) -> str:
    """
    Extract player name from Kalshi market title.
    e.g. "Houston Open: Will Scottie Scheffler finish top 10?" -> "scottie scheffler"
    """
    match = re.search(r"will (.+?) (?:finish|make|win|be)", title, re.IGNORECASE)
    if match:
        return match.group(1).strip().lower()
    return ""


def _fuzzy_match(name: str, candidates: dict, threshold: float = 0.75) -> Optional[tuple]:
    """
    Find the best matching player using Jaccard token similarity.
    Returns (matched_name, probs) or None.
    """
    name_tokens = set(name.lower().split())
    best_score = 0.0
    best_match = None

    for candidate, probs in candidates.items():
        cand_tokens = set(candidate.lower().split())
        if not name_tokens or not cand_tokens:
            continue
        intersection = name_tokens & cand_tokens
        union = name_tokens | cand_tokens
        score = len(intersection) / len(union)
        if score > best_score:
            best_score = score
            best_match = (candidate, probs)

    if best_score >= threshold:
        return best_match
    return None


class GolfEVScanner:
    """
    Scans Kalshi golf markets and compares against DataGolf probabilities.
    Flags markets where DataGolf probability exceeds Kalshi implied probability
    by at least min_edge.
    """

    def __init__(self, kalshi_client: KalshiClient, dg_api_key: str, min_edge: float = 0.03):
        self.kalshi = kalshi_client
        self.dg = DataGolfClient(dg_api_key)
        self.min_edge = min_edge

    def scan(self, market_types: Optional[list] = None) -> list:
        if market_types is None:
            market_types = list(GOLF_SERIES.keys())

        logger.info("Fetching DataGolf pre-tournament predictions...")
        event_name, dg_players = self.dg.get_player_probs()
        logger.info(f"DataGolf: {event_name} — {len(dg_players)} players loaded")

        opportunities = []

        for market_type in market_types:
            series_ticker = GOLF_SERIES.get(market_type)
            if not series_ticker:
                logger.warning(f"Unknown market type: {market_type}")
                continue

            logger.info(f"Scanning {series_ticker} ({market_type})...")
            markets = self._get_all_markets(series_ticker)
            logger.info(f"  {len(markets)} markets found")

            matched = 0
            for market in markets:
                opp = self._check_market(market, market_type, event_name, dg_players)
                if opp:
                    matched += 1
                    opportunities.append(opp)

            logger.info(f"  {matched} +EV opportunities in {market_type}")
            time.sleep(2)  # avoid rate limiting between series

        opportunities.sort(key=lambda o: o.edge, reverse=True)
        logger.info(f"Golf scan complete: {len(opportunities)} total +EV opportunities")
        return opportunities

    def _get_all_markets(self, series_ticker: str) -> list:
        markets = []
        cursor = None
        while True:
            resp = self.kalshi.get_markets(
                series_ticker=series_ticker, status="open", limit=1000, cursor=cursor
            )
            markets.extend(resp.get("markets", []))
            cursor = resp.get("cursor", "")
            if not cursor:
                break
        return markets

    def _check_market(self, market: dict, market_type: str, event_name: str, dg_players: dict) -> Optional[GolfEVOpportunity]:
        title = market.get("title", "")
        ticker = market.get("ticker", "")

        kalshi_name = _extract_player_from_title(title)
        if not kalshi_name:
            return None

        match = _fuzzy_match(kalshi_name, dg_players)
        if not match:
            logger.debug(f"No DataGolf match for: {kalshi_name}")
            return None

        dg_name, dg_probs = match
        dg_prob = dg_probs.get(market_type, 0)
        if dg_prob <= 0:
            return None

        try:
            book = self.kalshi.get_orderbook(ticker)
        except Exception as e:
            logger.debug(f"Orderbook fetch failed for {ticker}: {e}")
            return None

        # Check YES: buy YES if DataGolf says more likely than market implies
        yes_ask = book.best_yes_ask
        if yes_ask and yes_ask > 0:
            edge = dg_prob - yes_ask
            if edge >= self.min_edge:
                return GolfEVOpportunity(
                    player_name=kalshi_name.title(),
                    market_type=market_type,
                    event_name=event_name,
                    kalshi_ticker=ticker,
                    side="yes",
                    kalshi_price=yes_ask,
                    kalshi_implied_prob=yes_ask,
                    dg_prob=dg_prob,
                    edge=round(edge, 4),
                )

        # Check NO: buy NO if DataGolf says less likely than market implies
        no_ask = book.best_no_ask
        if no_ask and no_ask > 0:
            dg_prob_no = 1.0 - dg_prob
            edge_no = dg_prob_no - no_ask
            if edge_no >= self.min_edge:
                return GolfEVOpportunity(
                    player_name=kalshi_name.title(),
                    market_type=market_type,
                    event_name=event_name,
                    kalshi_ticker=ticker,
                    side="no",
                    kalshi_price=no_ask,
                    kalshi_implied_prob=no_ask,
                    dg_prob=dg_prob_no,
                    edge=round(edge_no, 4),
                )

        return None


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # Load .env
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())

    dg_key = os.getenv("DATAGOLF_API_KEY", "")
    if not dg_key:
        print("Error: DATAGOLF_API_KEY not set in .env")
        sys.exit(1)

    from config import load_config

    kalshi_config, _, _ = load_config()
    kalshi_client = KalshiClient(kalshi_config)

    min_edge = float(sys.argv[1]) if len(sys.argv) > 1 else 0.03
    market_types = sys.argv[2:] if len(sys.argv) > 2 else None

    scanner = GolfEVScanner(kalshi_client, dg_key, min_edge=min_edge)
    opportunities = scanner.scan(market_types)

    if not opportunities:
        print("\n  No +EV golf opportunities found.\n")
    else:
        print(f"\n{'='*70}")
        print(f"  GOLF +EV OPPORTUNITIES — {opportunities[0].event_name}")
        print(f"  {len(opportunities)} found | Min edge: {min_edge*100:.0f}%")
        print(f"{'='*70}")
        for opp in opportunities:
            print(f"\n  [{opp.market_type.upper()}] {opp.player_name}")
            print(f"  {opp.side.upper()} @ ${opp.kalshi_price:.2f} | "
                  f"DataGolf: {opp.dg_prob*100:.1f}% | "
                  f"Market: {opp.kalshi_implied_prob*100:.1f}% | "
                  f"Edge: {opp.edge_pct} | EV: ${opp.ev:.4f}")
            print(f"  Ticker: {opp.kalshi_ticker}")
        print(f"\n{'='*70}\n")
