"""
Discord Alert System

Sends rich embed notifications to Discord channels via webhooks.
No bot framework needed — just HTTP POST to webhook URLs.
"""
import time
import logging
from datetime import datetime, timezone
from typing import Optional

import requests

from config import DiscordConfig
from arb_detector import ArbOpportunity, EVOpportunity

logger = logging.getLogger(__name__)

# Color codes for embed severity
COLOR_ARB_HOT = 0xFF4500     # Orange-red: strong arb
COLOR_ARB_WARM = 0xFFA500    # Orange: moderate arb
COLOR_EV_POSITIVE = 0x00CC66 # Green: +EV signal
COLOR_INFO = 0x5865F2        # Discord blurple: informational
COLOR_ERROR = 0xED4245       # Red: error
COLOR_SCANNER = 0x9B59B6     # Purple: scanner status

KALSHI_BASE = "https://kalshi.com/markets"


class DiscordAlerts:
    """Sends formatted alerts to Discord via webhooks."""

    def __init__(self, config: DiscordConfig):
        self.config = config
        self._cooldowns: dict[str, float] = {}  # key -> last alert timestamp

    def _is_on_cooldown(self, key: str, cooldown_seconds: int = 300) -> bool:
        """Check if we've already alerted on this opportunity recently."""
        last_sent = self._cooldowns.get(key, 0)
        if time.time() - last_sent < cooldown_seconds:
            return True
        self._cooldowns[key] = time.time()
        return False

    def _send_webhook(self, webhook_url: str, payload: dict) -> bool:
        """Send a payload to a Discord webhook. Returns True on success."""
        if not webhook_url:
            logger.warning("No webhook URL configured, skipping alert")
            return False

        try:
            resp = requests.post(
                webhook_url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=5,
            )
            if resp.status_code == 204:
                return True
            elif resp.status_code == 429:
                retry_after = resp.json().get("retry_after", 1)
                logger.warning(f"Discord rate limited, retry after {retry_after}s")
                time.sleep(retry_after)
                return self._send_webhook(webhook_url, payload)
            else:
                logger.error(f"Discord webhook failed: {resp.status_code} {resp.text}")
                return False
        except Exception as e:
            logger.error(f"Discord webhook error: {e}")
            return False

    def send_arb_alert(self, opp: ArbOpportunity, cooldown: int = 300) -> bool:
        """Send an arbitrage opportunity alert to the #arb-alerts channel."""
        # Cooldown key: type + event + rounded edge
        cooldown_key = f"arb:{opp.arb_type}:{opp.event_ticker}:{opp.edge:.3f}"
        if self._is_on_cooldown(cooldown_key, cooldown):
            return False

        is_hot = opp.edge >= 0.02  # 2 cents+ is hot
        color = COLOR_ARB_HOT if is_hot else COLOR_ARB_WARM

        # Build contract details
        contract_lines = []
        for c in opp.contracts:
            line = (
                f"**{c['side'].upper()}** `{c['ticker']}` @ "
                f"${c['price']:.2f} — {c['size_available']:.0f} avail"
            )
            contract_lines.append(line)

        contracts_text = "\n".join(contract_lines)
        if len(contracts_text) > 1024:
            contracts_text = contracts_text[:1020] + "\n..."

        type_label = "BRACKET ARB" if opp.arb_type == "bracket" else "YES/NO ARB"
        emoji = "🔥" if is_hot else "⚡"

        embed = {
            "title": f"{emoji} {type_label} DETECTED",
            "description": f"**{opp.event_title}**",
            "color": color,
            "fields": [
                {
                    "name": "💰 Edge",
                    "value": f"${opp.edge:.4f} per set ({opp.edge_pct})",
                    "inline": True,
                },
                {
                    "name": "📦 Max Sets",
                    "value": f"{opp.max_sets}",
                    "inline": True,
                },
                {
                    "name": "💵 Max Profit",
                    "value": f"${opp.max_profit:.2f}",
                    "inline": True,
                },
                {
                    "name": "🎯 Total Cost",
                    "value": f"${opp.total_cost:.4f} per set",
                    "inline": True,
                },
                {
                    "name": "📋 Contracts",
                    "value": contracts_text,
                    "inline": False,
                },
            ],
            "footer": {"text": f"Event: {opp.event_ticker}"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Kalshi Edge Scanner",
            "embeds": [embed],
        }

        return self._send_webhook(self.config.arb_webhook_url, payload)

    def send_ev_alert(self, opp: EVOpportunity, cooldown: int = 300) -> bool:
        """Send a +EV opportunity alert to the #plus-ev-signals channel."""
        cooldown_key = f"ev:{opp.ticker}:{opp.side}:{opp.ev:.3f}"
        if self._is_on_cooldown(cooldown_key, cooldown):
            return False

        implied_prob = opp.market_price
        edge_over_market = opp.model_prob - implied_prob

        embed = {
            "title": f"📈 +EV SIGNAL: {opp.side.upper()} on {opp.ticker}",
            "description": f"**{opp.title}**",
            "color": COLOR_EV_POSITIVE,
            "fields": [
                {
                    "name": "Market Price",
                    "value": f"${opp.market_price:.2f} (implied {implied_prob*100:.1f}%)",
                    "inline": True,
                },
                {
                    "name": "Model Probability",
                    "value": f"{opp.model_prob*100:.1f}%",
                    "inline": True,
                },
                {
                    "name": "Expected Value",
                    "value": f"${opp.ev:.4f} per contract ({opp.ev_pct})",
                    "inline": True,
                },
                {
                    "name": "Edge Over Market",
                    "value": f"+{edge_over_market*100:.1f} percentage points",
                    "inline": True,
                },
                {
                    "name": "Liquidity",
                    "value": f"{opp.size_available:.0f} contracts at ask",
                    "inline": True,
                },
                {
                    "name": "Action",
                    "value": f"BUY **{opp.side.upper()}** @ ${opp.market_price:.2f}",
                    "inline": True,
                },
            ],
            "footer": {"text": f"Event: {opp.event_ticker}"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Kalshi Edge Scanner",
            "embeds": [embed],
        }

        return self._send_webhook(self.config.ev_webhook_url, payload)

    def send_scanner_status(
        self,
        events_scanned: int,
        markets_scanned: int,
        arb_count: int,
        ev_count: int,
        scan_duration: float,
    ) -> bool:
        """Send a scanner status update to the #market-scanner channel."""
        embed = {
            "title": "🔍 Scan Complete",
            "color": COLOR_SCANNER,
            "fields": [
                {"name": "Events Scanned", "value": str(events_scanned), "inline": True},
                {"name": "Markets Scanned", "value": str(markets_scanned), "inline": True},
                {"name": "Scan Duration", "value": f"{scan_duration:.1f}s", "inline": True},
                {"name": "Arb Opportunities", "value": str(arb_count), "inline": True},
                {"name": "+EV Signals", "value": str(ev_count), "inline": True},
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Kalshi Edge Scanner",
            "embeds": [embed],
        }

        return self._send_webhook(self.config.scanner_webhook_url, payload)

    def send_error(self, error_msg: str) -> bool:
        """Send an error notification."""
        embed = {
            "title": "❌ Scanner Error",
            "description": f"```{error_msg[:2000]}```",
            "color": COLOR_ERROR,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Kalshi Edge Scanner",
            "embeds": [embed],
        }

        # Send to log channel, fall back to scanner channel
        url = self.config.log_webhook_url or self.config.scanner_webhook_url
        return self._send_webhook(url, payload)

    def send_execution_log(
        self,
        action: str,
        ticker: str,
        side: str,
        price: float,
        quantity: int,
        order_id: str = "",
    ) -> bool:
        """Log an order execution to the #execution-log channel."""
        embed = {
            "title": f"🔧 ORDER {action.upper()}",
            "color": COLOR_INFO,
            "fields": [
                {"name": "Ticker", "value": f"`{ticker}`", "inline": True},
                {"name": "Side", "value": side.upper(), "inline": True},
                {"name": "Price", "value": f"${price:.2f}", "inline": True},
                {"name": "Quantity", "value": str(quantity), "inline": True},
                {"name": "Order ID", "value": f"`{order_id}`" if order_id else "—", "inline": True},
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Kalshi Edge Scanner",
            "embeds": [embed],
        }

        return self._send_webhook(self.config.log_webhook_url, payload)
