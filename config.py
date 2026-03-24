"""
Configuration for Kalshi Edge Scanner
"""
import os
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class KalshiConfig:
    """Kalshi API configuration."""
    base_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    demo_url: str = "https://demo-api.kalshi.co/trade-api/v2"
    api_key_id: str = ""
    private_key_path: str = ""
    use_demo: bool = False  # Set True to use demo/paper trading environment

    @property
    def active_url(self) -> str:
        return self.demo_url if self.use_demo else self.base_url


@dataclass
class DiscordConfig:
    """Discord webhook configuration."""
    arb_webhook_url: str = ""        # #arb-alerts channel
    ev_webhook_url: str = ""         # #plus-ev-signals channel
    log_webhook_url: str = ""        # #execution-log channel
    scanner_webhook_url: str = ""    # #market-scanner channel


@dataclass
class ScannerConfig:
    """Scanner behavior configuration."""
    # Minimum edge (in dollars) to trigger an arb alert
    min_arb_edge: float = 0.005          # $0.005 per contract set (half a cent)
    # Minimum +EV (as a ratio) to trigger an EV alert
    min_ev_threshold: float = 0.03       # 3% expected edge
    # Minimum liquidity (contracts) at the arb price to bother alerting
    min_liquidity: float = 5.0           # At least 5 contracts available
    # How often to poll markets (seconds)
    poll_interval: int = 15
    # Market status filter
    market_status: str = "open"
    # Categories to scan (empty = all)
    categories: list = field(default_factory=list)
    # Max concurrent event scans
    max_concurrent: int = 10
    # Cooldown: don't re-alert the same opportunity within N seconds
    alert_cooldown: int = 300


def load_config() -> tuple[KalshiConfig, DiscordConfig, ScannerConfig]:
    """Load configuration from environment variables."""
    kalshi = KalshiConfig(
        api_key_id=os.getenv("KALSHI_API_KEY_ID", ""),
        private_key_path=os.getenv("KALSHI_PRIVATE_KEY_PATH", ""),
        use_demo=os.getenv("KALSHI_USE_DEMO", "false").lower() == "true",
    )
    discord = DiscordConfig(
        arb_webhook_url=os.getenv("DISCORD_ARB_WEBHOOK", ""),
        ev_webhook_url=os.getenv("DISCORD_EV_WEBHOOK", ""),
        log_webhook_url=os.getenv("DISCORD_LOG_WEBHOOK", ""),
        scanner_webhook_url=os.getenv("DISCORD_SCANNER_WEBHOOK", ""),
    )
    scanner = ScannerConfig(
        min_arb_edge=float(os.getenv("MIN_ARB_EDGE", "0.005")),
        min_ev_threshold=float(os.getenv("MIN_EV_THRESHOLD", "0.03")),
        min_liquidity=float(os.getenv("MIN_LIQUIDITY", "5.0")),
        poll_interval=int(os.getenv("POLL_INTERVAL", "15")),
    )
    return kalshi, discord, scanner
