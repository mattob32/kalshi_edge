"""
Arbitrage & +EV Detection Engine

Detects three types of opportunities:
1. Bracket Arb   — buy YES on every contract in an event for < $1.00 total
2. Yes/No Arb    — buy YES + NO on a single contract for < $1.00
3. +EV Signals   — implied probability vs. your model's estimate
"""
import logging
from dataclasses import dataclass, field
from typing import Optional

from client import KalshiClient, Orderbook

logger = logging.getLogger(__name__)


@dataclass
class ArbOpportunity:
    """A detected arbitrage opportunity."""
    arb_type: str                # "bracket" or "yesno"
    event_ticker: str
    event_title: str
    total_cost: float            # Cost to buy the full set
    edge: float                  # Guaranteed profit per set (1.00 - total_cost)
    max_sets: int                # How many full sets you can buy at this price
    contracts: list[dict] = field(default_factory=list)
    # Each contract: {ticker, title, side, price, size_available}

    @property
    def edge_pct(self) -> str:
        return f"{self.edge / self.total_cost * 100:.2f}%"

    @property
    def max_profit(self) -> float:
        return round(self.edge * self.max_sets, 4)


@dataclass
class EVOpportunity:
    """A detected +EV opportunity."""
    ticker: str
    title: str
    event_ticker: str
    event_title: str
    side: str                    # "yes" or "no"
    market_price: float          # Price you'd pay
    model_prob: float            # Your model's estimated true probability
    ev: float                    # Expected value per contract
    size_available: float

    @property
    def ev_pct(self) -> str:
        return f"{self.ev / self.market_price * 100:.2f}%"


class ArbDetector:
    """
    Scans Kalshi events for arbitrage and +EV opportunities.
    """

    def __init__(self, client: KalshiClient, min_edge: float = 0.005, min_liquidity: float = 5.0):
        self.client = client
        self.min_edge = min_edge
        self.min_liquidity = min_liquidity

    def scan_bracket_arb(self, event: dict) -> Optional[ArbOpportunity]:
        """
        Check if buying YES on every market in a bracket event costs < $1.00.

        For an event with mutually exclusive outcomes (e.g., temperature brackets),
        exactly one contract settles YES at $1.00 and the rest settle at $0.
        If the total cost to buy YES across all brackets < $1.00, that's free money.
        """
        markets = event.get("markets", [])
        if len(markets) < 2:
            return None  # Need multiple brackets for this arb

        contracts = []
        total_cost = 0.0
        min_size = float("inf")
        failed = False

        for market in markets:
            ticker = market.get("ticker", "")
            title = market.get("title", "")

            # Skip closed/settled markets
            if market.get("status") != "open":
                continue

            try:
                book = self.client.get_orderbook(ticker)
            except Exception as e:
                logger.debug(f"Orderbook fetch failed for {ticker}: {e}")
                failed = True
                break

            # Best YES ask = cheapest price to buy YES = 1 - best NO bid
            yes_ask = book.best_yes_ask
            if yes_ask is None:
                # No liquidity on NO side → can't determine YES ask
                failed = True
                break

            size_at_ask = book.yes_ask_size  # = size at best no bid
            if size_at_ask < 1.0:
                failed = True
                break

            total_cost += yes_ask
            min_size = min(min_size, size_at_ask)
            contracts.append({
                "ticker": ticker,
                "title": title,
                "side": "yes",
                "price": yes_ask,
                "size_available": size_at_ask,
            })

        if failed or not contracts:
            return None

        # Check: do we have all markets in the event?
        open_markets = [m for m in markets if m.get("status") == "open"]
        if len(contracts) != len(open_markets):
            return None

        edge = round(1.0 - total_cost, 6)

        if edge < self.min_edge:
            return None

        if min_size < self.min_liquidity:
            return None

        max_sets = int(min_size)

        return ArbOpportunity(
            arb_type="bracket",
            event_ticker=event.get("event_ticker", event.get("ticker", "")),
            event_title=event.get("title", ""),
            total_cost=round(total_cost, 4),
            edge=round(edge, 4),
            max_sets=max_sets,
            contracts=contracts,
        )

    def scan_yesno_arb(self, market: dict) -> Optional[ArbOpportunity]:
        """
        Check if buying both YES and NO on a single contract costs < $1.00.

        This happens when: best_yes_ask + best_no_ask < 1.00
        Rare on a single exchange, but possible in thin/volatile books.
        """
        ticker = market.get("ticker", "")

        try:
            book = self.client.get_orderbook(ticker)
        except Exception as e:
            logger.debug(f"Orderbook fetch failed for {ticker}: {e}")
            return None

        yes_ask = book.best_yes_ask
        no_ask = book.best_no_ask

        if yes_ask is None or no_ask is None:
            return None

        total_cost = yes_ask + no_ask
        edge = round(1.0 - total_cost, 6)

        if edge < self.min_edge:
            return None

        # Liquidity is limited by the smaller side
        min_size = min(book.yes_ask_size, book.no_ask_size)

        if min_size < self.min_liquidity:
            return None

        return ArbOpportunity(
            arb_type="yesno",
            event_ticker=market.get("event_ticker", ""),
            event_title="",
            total_cost=round(total_cost, 4),
            edge=round(edge, 4),
            max_sets=int(min_size),
            contracts=[
                {
                    "ticker": ticker,
                    "title": market.get("title", ""),
                    "side": "yes",
                    "price": yes_ask,
                    "size_available": book.yes_ask_size,
                },
                {
                    "ticker": ticker,
                    "title": market.get("title", ""),
                    "side": "no",
                    "price": no_ask,
                    "size_available": book.no_ask_size,
                },
            ],
        )

    def scan_ev(
        self,
        market: dict,
        model_prob_yes: float,
    ) -> Optional[EVOpportunity]:
        """
        Check if a market is +EV given your model's probability estimate.

        model_prob_yes: your estimate of P(YES) between 0 and 1.
        """
        ticker = market.get("ticker", "")

        try:
            book = self.client.get_orderbook(ticker)
        except Exception as e:
            logger.debug(f"Orderbook fetch failed for {ticker}: {e}")
            return None

        opportunities = []

        # Check YES side: buy YES if model says it's worth more than the ask
        yes_ask = book.best_yes_ask
        if yes_ask is not None and yes_ask > 0:
            ev_yes = model_prob_yes * 1.0 - yes_ask  # EV per contract
            if ev_yes > 0:
                opportunities.append(EVOpportunity(
                    ticker=ticker,
                    title=market.get("title", ""),
                    event_ticker=market.get("event_ticker", ""),
                    event_title="",
                    side="yes",
                    market_price=yes_ask,
                    model_prob=model_prob_yes,
                    ev=round(ev_yes, 4),
                    size_available=book.yes_ask_size,
                ))

        # Check NO side: buy NO if model says YES is less likely than implied
        no_ask = book.best_no_ask
        model_prob_no = 1.0 - model_prob_yes
        if no_ask is not None and no_ask > 0:
            ev_no = model_prob_no * 1.0 - no_ask
            if ev_no > 0:
                opportunities.append(EVOpportunity(
                    ticker=ticker,
                    title=market.get("title", ""),
                    event_ticker=market.get("event_ticker", ""),
                    event_title="",
                    side="no",
                    market_price=no_ask,
                    model_prob=model_prob_no,
                    ev=round(ev_no, 4),
                    size_available=book.no_ask_size,
                ))

        # Return the better opportunity if any
        if not opportunities:
            return None
        return max(opportunities, key=lambda o: o.ev)


class MultiEventScanner:
    """
    High-level scanner that iterates over all open Kalshi events
    and returns detected opportunities.
    """

    def __init__(self, client: KalshiClient, detector: ArbDetector):
        self.client = client
        self.detector = detector

    def scan_all_bracket_arbs(self) -> list[ArbOpportunity]:
        """Scan every open event for bracket arbitrage."""
        logger.info("Fetching all open events...")
        events = self.client.get_all_events_paginated(status="open", with_nested_markets=True)
        logger.info(f"Found {len(events)} open events")

        opportunities = []
        multi_market_events = [e for e in events if len(e.get("markets", [])) >= 2]
        logger.info(f"Scanning {len(multi_market_events)} multi-market events for bracket arb...")

        for event in multi_market_events:
            try:
                opp = self.detector.scan_bracket_arb(event)
                if opp:
                    logger.info(
                        f"BRACKET ARB: {opp.event_title} | "
                        f"Edge: ${opp.edge:.4f} ({opp.edge_pct}) | "
                        f"Max profit: ${opp.max_profit:.2f}"
                    )
                    opportunities.append(opp)
            except Exception as e:
                logger.error(f"Error scanning event {event.get('ticker', '?')}: {e}")

        return opportunities

    def scan_all_yesno_arbs(self, markets: Optional[list[dict]] = None) -> list[ArbOpportunity]:
        """Scan markets for yes/no mispricing."""
        if markets is None:
            logger.info("Fetching all open markets...")
            resp = self.client.get_markets(status="open", limit=1000)
            markets = resp.get("markets", [])

        # Pre-filter: yes/no arb requires yes_ask + no_ask < 1.00
        # which equals (1 - no_bid) + (1 - yes_bid) < 1.00
        # which equals yes_bid + no_bid > 1.00
        # Markets that don't come close can be skipped without an orderbook call.
        candidates = []
        for m in markets:
            yes_bid = m.get("yes_bid") or m.get("yes_price") or 0
            no_bid = m.get("no_bid") or m.get("no_price") or 0
            if isinstance(yes_bid, str):
                yes_bid = float(yes_bid) / 100 if float(yes_bid) > 1 else float(yes_bid)
            if isinstance(no_bid, str):
                no_bid = float(no_bid) / 100 if float(no_bid) > 1 else float(no_bid)
            if yes_bid + no_bid >= 0.99:
                candidates.append(m)

        logger.info(f"Scanning {len(candidates)}/{len(markets)} markets for yes/no arb (pre-filtered)...")

        opportunities = []
        for market in candidates:
            try:
                opp = self.detector.scan_yesno_arb(market)
                if opp:
                    logger.info(
                        f"YES/NO ARB: {market.get('title', '')} | "
                        f"Edge: ${opp.edge:.4f} ({opp.edge_pct})"
                    )
                    opportunities.append(opp)
            except Exception as e:
                logger.error(f"Error scanning market {market.get('ticker', '?')}: {e}")

        return opportunities
