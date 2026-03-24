"""
Cross-Platform Arbitrage Scanner

Compares prices on the same events between Kalshi and Polymarket
to find cross-platform arbitrage opportunities.

The approach:
  1. Fetch active markets from both platforms (public APIs, no auth)
  2. Match equivalent markets using fuzzy text matching on titles
  3. Compare YES prices across platforms
  4. If Kalshi YES + Polymarket NO < $1.00 (or vice versa), that's arb

Cross-platform arb is harder to execute (requires accounts and funds
on both platforms) but offers higher edges than single-platform arb
because the books are completely separate.
"""
import re
import logging
from dataclasses import dataclass, field
from typing import Optional
from difflib import SequenceMatcher

import requests

from client import KalshiClient

logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Polymarket Client (Read-Only, No Auth)
# ──────────────────────────────────────────────

class PolymarketClient:
    """
    Minimal read-only client for Polymarket's public APIs.
    Gamma API: market discovery (no auth).
    CLOB API: orderbook/prices (no auth for reads).
    """

    GAMMA_URL = "https://gamma-api.polymarket.com"
    CLOB_URL = "https://clob.polymarket.com"

    def __init__(self):
        self.session = requests.Session()

    def get_markets(
        self,
        active: bool = True,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        """Fetch markets from the Gamma API."""
        params = {
            "active": str(active).lower(),
            "closed": "false",
            "limit": limit,
            "offset": offset,
        }
        try:
            resp = self.session.get(
                f"{self.GAMMA_URL}/markets",
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.error(f"Polymarket Gamma API error: {e}")
            return []

    def get_all_active_markets(self, max_pages: int = 10) -> list[dict]:
        """Paginate through all active Polymarket markets."""
        all_markets = []
        for page in range(max_pages):
            markets = self.get_markets(
                active=True,
                limit=100,
                offset=page * 100,
            )
            if not markets:
                break
            all_markets.extend(markets)
            if len(markets) < 100:
                break
        return all_markets

    def get_midpoint(self, token_id: str) -> Optional[float]:
        """Get the midpoint price for a token."""
        try:
            resp = self.session.get(
                f"{self.CLOB_URL}/midpoint",
                params={"token_id": token_id},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            return float(data.get("mid", 0))
        except Exception as e:
            logger.debug(f"Midpoint fetch failed for {token_id}: {e}")
            return None

    def get_price(self, token_id: str, side: str = "BUY") -> Optional[float]:
        """Get the best price for a token."""
        try:
            resp = self.session.get(
                f"{self.CLOB_URL}/price",
                params={"token_id": token_id, "side": side},
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            return float(data.get("price", 0))
        except Exception as e:
            logger.debug(f"Price fetch failed for {token_id}: {e}")
            return None

    def get_orderbook(self, token_id: str) -> Optional[dict]:
        """Get the full orderbook for a token."""
        try:
            resp = self.session.get(
                f"{self.CLOB_URL}/book",
                params={"token_id": token_id},
                timeout=10,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            logger.debug(f"Orderbook fetch failed for {token_id}: {e}")
            return None


# ──────────────────────────────────────────────
# Market Matching
# ──────────────────────────────────────────────

def normalize_title(title: str) -> str:
    """Normalize a market title for comparison."""
    title = title.lower().strip()
    # Remove common noise words
    for word in ["will ", "the ", "a ", "an ", "?", ".", "!"]:
        title = title.replace(word, "")
    # Normalize whitespace
    title = re.sub(r"\s+", " ", title).strip()
    return title


def fuzzy_match_score(title_a: str, title_b: str) -> float:
    """Return similarity score between 0-1 for two market titles."""
    norm_a = normalize_title(title_a)
    norm_b = normalize_title(title_b)
    return SequenceMatcher(None, norm_a, norm_b).ratio()


@dataclass
class MarketPair:
    """A matched pair of markets on different platforms."""
    kalshi_ticker: str
    kalshi_title: str
    kalshi_yes_ask: Optional[float]
    kalshi_no_ask: Optional[float]

    poly_question: str
    poly_token_yes: str
    poly_token_no: str
    poly_yes_price: Optional[float]
    poly_no_price: Optional[float]

    match_score: float  # Fuzzy match confidence 0-1

    @property
    def kalshi_url(self) -> str:
        return f"https://kalshi.com/markets/{self.kalshi_ticker}"


@dataclass
class CrossPlatformArb:
    """A detected cross-platform arbitrage opportunity."""
    pair: MarketPair
    strategy: str        # e.g., "Buy YES on Kalshi + Buy NO on Polymarket"
    kalshi_side: str      # "yes" or "no"
    kalshi_price: float
    poly_side: str        # "yes" or "no"
    poly_price: float
    total_cost: float
    edge: float           # 1.00 - total_cost
    description: str


# ──────────────────────────────────────────────
# Cross-Platform Scanner
# ──────────────────────────────────────────────

class CrossPlatformScanner:
    """
    Finds matching markets between Kalshi and Polymarket,
    then checks for cross-platform arbitrage.
    """

    def __init__(
        self,
        kalshi_client: KalshiClient,
        min_match_score: float = 0.65,
        min_edge: float = 0.01,
    ):
        self.kalshi = kalshi_client
        self.poly = PolymarketClient()
        self.min_match_score = min_match_score
        self.min_edge = min_edge

    def find_matching_markets(self) -> list[MarketPair]:
        """
        Fetch markets from both platforms and find pairs that
        refer to the same real-world event.
        """
        logger.info("Fetching Kalshi markets...")
        kalshi_resp = self.kalshi.get_markets(status="open", limit=1000)
        kalshi_markets = kalshi_resp.get("markets", [])

        logger.info("Fetching Polymarket markets...")
        poly_markets = self.poly.get_all_active_markets(max_pages=5)

        logger.info(
            f"Matching {len(kalshi_markets)} Kalshi markets "
            f"against {len(poly_markets)} Polymarket markets..."
        )

        # Build a lookup of Polymarket titles
        poly_lookup = []
        for pm in poly_markets:
            question = pm.get("question", "") or pm.get("title", "")
            tokens = pm.get("tokens", [])
            if not question or not tokens:
                continue
            poly_lookup.append({
                "question": question,
                "tokens": tokens,
                "slug": pm.get("slug", ""),
                "market": pm,
            })

        pairs = []

        for km in kalshi_markets:
            k_title = km.get("title", "")
            k_ticker = km.get("ticker", "")

            if not k_title:
                continue

            # Find best Polymarket match
            best_match = None
            best_score = 0.0

            for pl in poly_lookup:
                score = fuzzy_match_score(k_title, pl["question"])
                if score > best_score:
                    best_score = score
                    best_match = pl

            if best_match and best_score >= self.min_match_score:
                # Extract Polymarket token IDs
                tokens = best_match["tokens"]
                yes_token = ""
                no_token = ""

                for t in tokens:
                    outcome = t.get("outcome", "").lower()
                    token_id = t.get("token_id", "")
                    if outcome == "yes":
                        yes_token = token_id
                    elif outcome == "no":
                        no_token = token_id

                if not yes_token:
                    continue

                pair = MarketPair(
                    kalshi_ticker=k_ticker,
                    kalshi_title=k_title,
                    kalshi_yes_ask=None,
                    kalshi_no_ask=None,
                    poly_question=best_match["question"],
                    poly_token_yes=yes_token,
                    poly_token_no=no_token,
                    poly_yes_price=None,
                    poly_no_price=None,
                    match_score=best_score,
                )
                pairs.append(pair)

        logger.info(f"Found {len(pairs)} matching market pairs")

        # Sort by match confidence
        pairs.sort(key=lambda p: p.match_score, reverse=True)
        return pairs

    def enrich_prices(self, pair: MarketPair) -> MarketPair:
        """Fetch current prices for both sides of a market pair."""
        # Kalshi orderbook
        try:
            book = self.kalshi.get_orderbook(pair.kalshi_ticker)
            pair.kalshi_yes_ask = book.best_yes_ask
            pair.kalshi_no_ask = book.best_no_ask
        except Exception as e:
            logger.debug(f"Kalshi orderbook failed for {pair.kalshi_ticker}: {e}")

        # Polymarket prices
        if pair.poly_token_yes:
            pair.poly_yes_price = self.poly.get_price(pair.poly_token_yes, "BUY")
        if pair.poly_token_no:
            pair.poly_no_price = self.poly.get_price(pair.poly_token_no, "BUY")

        return pair

    def check_arb(self, pair: MarketPair) -> Optional[CrossPlatformArb]:
        """
        Check if a market pair has cross-platform arbitrage.

        Strategy 1: Buy YES on Kalshi + Buy NO on Polymarket
          → If kalshi_yes_ask + poly_no_price < 1.00
        Strategy 2: Buy NO on Kalshi + Buy YES on Polymarket
          → If kalshi_no_ask + poly_yes_price < 1.00
        """
        opportunities = []

        # Strategy 1: Kalshi YES + Poly NO
        if pair.kalshi_yes_ask is not None and pair.poly_no_price is not None:
            total = pair.kalshi_yes_ask + pair.poly_no_price
            edge = 1.0 - total
            if edge >= self.min_edge:
                opportunities.append(CrossPlatformArb(
                    pair=pair,
                    strategy="Buy YES on Kalshi + Buy NO on Polymarket",
                    kalshi_side="yes",
                    kalshi_price=pair.kalshi_yes_ask,
                    poly_side="no",
                    poly_price=pair.poly_no_price,
                    total_cost=round(total, 4),
                    edge=round(edge, 4),
                    description=(
                        f"Kalshi YES @ ${pair.kalshi_yes_ask:.2f} + "
                        f"Poly NO @ ${pair.poly_no_price:.2f} = "
                        f"${total:.4f} (edge: ${edge:.4f})"
                    ),
                ))

        # Strategy 2: Kalshi NO + Poly YES
        if pair.kalshi_no_ask is not None and pair.poly_yes_price is not None:
            total = pair.kalshi_no_ask + pair.poly_yes_price
            edge = 1.0 - total
            if edge >= self.min_edge:
                opportunities.append(CrossPlatformArb(
                    pair=pair,
                    strategy="Buy NO on Kalshi + Buy YES on Polymarket",
                    kalshi_side="no",
                    kalshi_price=pair.kalshi_no_ask,
                    poly_side="yes",
                    poly_price=pair.poly_yes_price,
                    total_cost=round(total, 4),
                    edge=round(edge, 4),
                    description=(
                        f"Kalshi NO @ ${pair.kalshi_no_ask:.2f} + "
                        f"Poly YES @ ${pair.poly_yes_price:.2f} = "
                        f"${total:.4f} (edge: ${edge:.4f})"
                    ),
                ))

        if not opportunities:
            return None

        # Return the better opportunity
        return max(opportunities, key=lambda o: o.edge)

    def scan(self) -> list[CrossPlatformArb]:
        """
        Full scan: find matching markets, enrich prices, check for arb.
        """
        pairs = self.find_matching_markets()

        logger.info(f"Enriching prices for {len(pairs)} pairs...")
        arbs = []

        for pair in pairs:
            self.enrich_prices(pair)
            arb = self.check_arb(pair)
            if arb:
                logger.info(
                    f"CROSS-PLATFORM ARB: {pair.kalshi_title}\n"
                    f"  {arb.description}\n"
                    f"  Match confidence: {pair.match_score:.0%}"
                )
                arbs.append(arb)

        logger.info(f"Cross-platform scan complete: {len(arbs)} opportunities")
        return arbs


# ──────────────────────────────────────────────
# Discord Alert for Cross-Platform Arb
# ──────────────────────────────────────────────

def format_cross_arb_embed(arb: CrossPlatformArb) -> dict:
    """Format a cross-platform arb as a Discord embed."""
    return {
        "title": f"🌐 CROSS-PLATFORM ARB",
        "description": f"**{arb.pair.kalshi_title}**",
        "color": 0xFF6B35,  # Orange
        "fields": [
            {
                "name": "Strategy",
                "value": arb.strategy,
                "inline": False,
            },
            {
                "name": "Kalshi",
                "value": f"{arb.kalshi_side.upper()} @ ${arb.kalshi_price:.2f}\n`{arb.pair.kalshi_ticker}`",
                "inline": True,
            },
            {
                "name": "Polymarket",
                "value": f"{arb.poly_side.upper()} @ ${arb.poly_price:.2f}",
                "inline": True,
            },
            {
                "name": "💰 Edge",
                "value": f"${arb.edge:.4f} ({arb.edge/arb.total_cost*100:.1f}%)",
                "inline": True,
            },
            {
                "name": "Total Cost",
                "value": f"${arb.total_cost:.4f}",
                "inline": True,
            },
            {
                "name": "Match Confidence",
                "value": f"{arb.pair.match_score:.0%}",
                "inline": True,
            },
        ],
    }


# ──────────────────────────────────────────────
# Standalone runner
# ──────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    from config import KalshiConfig

    client = KalshiClient(KalshiConfig())
    scanner = CrossPlatformScanner(client, min_match_score=0.60, min_edge=0.005)

    print("\n🌐 Cross-Platform Arb Scanner (Kalshi vs Polymarket)")
    print("=" * 60)

    # First, just show matched pairs
    pairs = scanner.find_matching_markets()

    if pairs:
        print(f"\nMatched {len(pairs)} market pairs:\n")
        for p in pairs[:20]:
            print(f"  [{p.match_score:.0%}] Kalshi: {p.kalshi_title}")
            print(f"         Poly:   {p.poly_question}")
            print()

        # Now check for arb
        print("\nChecking prices for arbitrage...\n")
        arbs = []
        for pair in pairs:
            scanner.enrich_prices(pair)
            arb = scanner.check_arb(pair)
            if arb:
                arbs.append(arb)
                print(f"  🎯 ARB: {arb.description}")
                print(f"     {arb.strategy}")
                print()

        if not arbs:
            print("  No cross-platform arb found in this scan.")
    else:
        print("\n  No matching markets found between platforms.")

    print("\n" + "=" * 60)
