"""
Kalshi API Client

Handles authentication (RSA-PSS signing) and all API calls.
Public endpoints (markets, orderbooks) work without auth.
Portfolio/order endpoints require API key + private key.
"""
import time
import base64
import logging
from typing import Any, Optional
from dataclasses import dataclass

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.backends import default_backend

from config import KalshiConfig

logger = logging.getLogger(__name__)


@dataclass
class OrderbookLevel:
    """A single price level in the orderbook."""
    price: float   # Dollar price (e.g., 0.55)
    size: float    # Number of contracts


@dataclass
class Orderbook:
    """Parsed orderbook for a market."""
    ticker: str
    yes_bids: list[OrderbookLevel]  # People wanting to BUY yes
    no_bids: list[OrderbookLevel]   # People wanting to BUY no

    @property
    def best_yes_bid(self) -> Optional[float]:
        """Highest price someone will pay for YES."""
        return max((l.price for l in self.yes_bids), default=None)

    @property
    def best_no_bid(self) -> Optional[float]:
        """Highest price someone will pay for NO."""
        return max((l.price for l in self.no_bids), default=None)

    @property
    def best_yes_ask(self) -> Optional[float]:
        """
        Cheapest price to BUY yes.
        = 1.00 - best NO bid (someone selling NO at X is selling YES at 1-X).
        """
        if self.best_no_bid is not None:
            return round(1.0 - self.best_no_bid, 4)
        return None

    @property
    def best_no_ask(self) -> Optional[float]:
        """
        Cheapest price to BUY no.
        = 1.00 - best YES bid.
        """
        if self.best_yes_bid is not None:
            return round(1.0 - self.best_yes_bid, 4)
        return None

    @property
    def yes_ask_size(self) -> float:
        """Size available at the best yes ask (= size at best no bid)."""
        if not self.no_bids:
            return 0.0
        best_price = self.best_no_bid
        return sum(l.size for l in self.no_bids if l.price == best_price)

    @property
    def no_ask_size(self) -> float:
        """Size available at the best no ask (= size at best yes bid)."""
        if not self.yes_bids:
            return 0.0
        best_price = self.best_yes_bid
        return sum(l.size for l in self.yes_bids if l.price == best_price)


class KalshiClient:
    """Client for the Kalshi v2 REST API."""

    def __init__(self, config: KalshiConfig):
        self.config = config
        self.base_url = config.active_url
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})
        self._private_key = None

        # Load private key if path provided (needed for authenticated endpoints)
        if config.private_key_path:
            self._load_private_key()

    def _load_private_key(self):
        """Load RSA private key from PEM file."""
        try:
            with open(self.config.private_key_path, "rb") as f:
                self._private_key = serialization.load_pem_private_key(
                    f.read(), password=None, backend=default_backend()
                )
            logger.info("Private key loaded successfully")
        except Exception as e:
            logger.warning(f"Could not load private key: {e}. Auth endpoints won't work.")

    def _sign_request(self, method: str, path: str) -> dict[str, str]:
        """
        Generate RSA-PSS auth headers for a request.
        Signature = RSA-PSS-SHA256(timestamp_ms + method + path_without_query)
        """
        if not self._private_key or not self.config.api_key_id:
            return {}

        timestamp_ms = str(int(time.time() * 1000))
        path_clean = path.split("?")[0]
        message = f"{timestamp_ms}{method.upper()}{path_clean}"

        signature = self._private_key.sign(
            message.encode("utf-8"),
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=hashes.SHA256().digest_size,
            ),
            hashes.SHA256(),
        )

        return {
            "KALSHI-ACCESS-KEY": self.config.api_key_id,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("utf-8"),
        }

    def _get(self, path: str, params: Optional[dict] = None, auth: bool = False) -> dict:
        """Make a GET request."""
        url = f"{self.base_url}{path}"
        headers = self._sign_request("GET", path) if auth else {}

        resp = self.session.get(url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, data: dict, auth: bool = True) -> dict:
        """Make a POST request (always authenticated)."""
        url = f"{self.base_url}{path}"
        headers = self._sign_request("POST", path) if auth else {}

        resp = self.session.post(url, json=data, headers=headers, timeout=10)
        resp.raise_for_status()
        return resp.json()

    # ──────────────────────────────────────────────
    # Public endpoints (no auth required)
    # ──────────────────────────────────────────────

    def get_events(
        self,
        status: str = "open",
        series_ticker: Optional[str] = None,
        with_nested_markets: bool = True,
        limit: int = 200,
        cursor: Optional[str] = None,
    ) -> dict:
        """Get events (collections of related markets)."""
        params = {
            "status": status,
            "with_nested_markets": str(with_nested_markets).lower(),
            "limit": limit,
        }
        if series_ticker:
            params["series_ticker"] = series_ticker
        if cursor:
            params["cursor"] = cursor
        return self._get("/events", params=params)

    def get_event(self, event_ticker: str, with_nested_markets: bool = True) -> dict:
        """Get a single event by ticker."""
        params = {"with_nested_markets": str(with_nested_markets).lower()}
        return self._get(f"/events/{event_ticker}", params=params)

    def get_markets(
        self,
        status: str = "open",
        event_ticker: Optional[str] = None,
        series_ticker: Optional[str] = None,
        limit: int = 1000,
        cursor: Optional[str] = None,
    ) -> dict:
        """Get markets with optional filters."""
        params = {"status": status, "limit": limit}
        if event_ticker:
            params["event_ticker"] = event_ticker
        if series_ticker:
            params["series_ticker"] = series_ticker
        if cursor:
            params["cursor"] = cursor
        return self._get("/markets", params=params)

    def get_market(self, ticker: str) -> dict:
        """Get a single market by ticker."""
        return self._get(f"/markets/{ticker}")

    def get_orderbook(self, ticker: str) -> Orderbook:
        """
        Get the orderbook for a market. Returns parsed Orderbook object.

        The API returns:
          yes_dollars: [[price_str, size_str], ...]  — YES bids
          no_dollars: [[price_str, size_str], ...]   — NO bids
        """
        data = self._get(f"/markets/{ticker}/orderbook")
        book = data.get("orderbook_fp", {})

        yes_bids = [
            OrderbookLevel(price=float(p), size=float(s))
            for p, s in book.get("yes_dollars", [])
        ]
        no_bids = [
            OrderbookLevel(price=float(p), size=float(s))
            for p, s in book.get("no_dollars", [])
        ]

        return Orderbook(ticker=ticker, yes_bids=yes_bids, no_bids=no_bids)

    def get_series(self) -> dict:
        """Get all series (recurring event templates)."""
        return self._get("/series")

    def get_all_events_paginated(
        self, status: str = "open", with_nested_markets: bool = True
    ) -> list[dict]:
        """Paginate through all events and return the full list."""
        all_events = []
        cursor = None

        while True:
            resp = self.get_events(
                status=status,
                with_nested_markets=with_nested_markets,
                limit=200,
                cursor=cursor,
            )
            events = resp.get("events", [])
            all_events.extend(events)

            cursor = resp.get("cursor", "")
            if not cursor or not events:
                break

        return all_events

    # ──────────────────────────────────────────────
    # Authenticated endpoints (require API key)
    # ──────────────────────────────────────────────

    def get_balance(self) -> dict:
        """Get account balance."""
        return self._get("/portfolio/balance", auth=True)

    def get_positions(self) -> dict:
        """Get current positions."""
        return self._get("/portfolio/positions", auth=True)

    def place_order(
        self,
        ticker: str,
        side: str,          # "yes" or "no"
        action: str,        # "buy" or "sell"
        count: int,
        price_dollars: str,  # e.g. "0.5500"
        time_in_force: str = "gtc",  # "gtc", "ioc", "fill_or_kill"
    ) -> dict:
        """Place a limit order."""
        order_data = {
            "ticker": ticker,
            "side": side,
            "action": action,
            "count": count,
            "type": "limit",
            "time_in_force": time_in_force,
        }
        if side == "yes":
            order_data["yes_price_dollars"] = price_dollars
        else:
            order_data["no_price_dollars"] = price_dollars

        return self._post("/portfolio/orders", data=order_data)

    def place_batch_orders(self, orders: list[dict]) -> dict:
        """Place multiple orders at once (useful for arb execution)."""
        return self._post("/portfolio/orders/batched", data={"orders": orders})
