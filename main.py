"""
Kalshi Edge Scanner — Main Entry Point

Runs a continuous loop scanning for arbitrage and +EV opportunities
on Kalshi prediction markets, sending alerts to Discord.

Usage:
    # Scan once and exit:
    python main.py --once

    # Run continuously:
    python main.py

    # Scan modes (can combine):
    python main.py --once --arb              # Bracket + yes/no arb only
    python main.py --once --weather          # Weather +EV only
    python main.py --once --cross            # Cross-platform arb only
    python main.py --once --all              # Everything (default)

    # Dry-run with auto-execution logging:
    python main.py --execute --dry-run

    # Live execution (careful!):
    python main.py --execute

    # Standalone weather scan for Austin:
    python weather_model.py AUS

    # Standalone cross-platform scan:
    python cross_platform.py
"""
import argparse
import logging
import os
import signal
import sys
import time

from config import load_config, KalshiConfig, DiscordConfig, ScannerConfig
from client import KalshiClient
from arb_detector import ArbDetector, MultiEventScanner
from discord_alerts import DiscordAlerts
from executor import Executor
from weather_model import WeatherEVScanner
from cross_platform import CrossPlatformScanner, format_cross_arb_embed

# Load .env file if present (no external dependency needed)
_env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(_env_path):
    with open(_env_path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("kalshi_edge")

# Graceful shutdown
_running = True

def _handle_signal(sig, frame):
    global _running
    logger.info("Shutdown signal received, finishing current scan...")
    _running = False

signal.signal(signal.SIGINT, _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


def run_scan(
    scanner: MultiEventScanner,
    alerts: DiscordAlerts,
    executor: Executor | None,
    config: ScannerConfig,
    weather_scanner: WeatherEVScanner | None = None,
    cross_scanner: CrossPlatformScanner | None = None,
    modes: set[str] | None = None,
) -> dict:
    """Run a single scan cycle. Returns summary stats."""
    if modes is None:
        modes = {"arb", "weather", "cross"}

    start = time.time()
    all_arbs = []
    ev_opps = []
    cross_arbs = []
    markets = []

    # ── Bracket + Yes/No Arb Scan ──
    if "arb" in modes:
        bracket_opps = scanner.scan_all_bracket_arbs()

        try:
            resp = scanner.client.get_markets(status="open", limit=1000)
            markets = resp.get("markets", [])
            cursor = resp.get("cursor", "")
            while cursor:
                resp = scanner.client.get_markets(status="open", limit=1000, cursor=cursor)
                markets.extend(resp.get("markets", []))
                cursor = resp.get("cursor", "")
        except Exception as e:
            logger.error(f"Failed to fetch markets: {e}")

        yesno_opps = scanner.scan_all_yesno_arbs(markets)
        all_arbs = bracket_opps + yesno_opps

        for opp in all_arbs:
            alerts.send_arb_alert(opp, cooldown=config.alert_cooldown)
            if executor:
                if opp.arb_type == "bracket":
                    executor.execute_bracket_arb(opp)
                elif opp.arb_type == "yesno":
                    executor.execute_yesno_arb(opp)

    # ── Weather +EV Scan ──
    if "weather" in modes and weather_scanner:
        try:
            ev_opps = weather_scanner.scan_all_cities()
            for opp in ev_opps:
                alerts.send_ev_alert(opp, cooldown=config.alert_cooldown)
            weather_scanner.clear_cache()
        except Exception as e:
            logger.error(f"Weather scan failed: {e}", exc_info=True)

    # ── Cross-Platform Arb Scan ──
    if "cross" in modes and cross_scanner:
        try:
            cross_arbs = cross_scanner.scan()
            for arb in cross_arbs:
                embed = format_cross_arb_embed(arb)
                payload = {"username": "Kalshi Edge Scanner", "embeds": [embed]}
                if alerts.config.arb_webhook_url:
                    alerts._send_webhook(alerts.config.arb_webhook_url, payload)
        except Exception as e:
            logger.error(f"Cross-platform scan failed: {e}", exc_info=True)

    # ── Summary ──
    duration = time.time() - start

    logger.info(
        f"Scan complete in {duration:.1f}s — "
        f"{len(all_arbs)} arbs, {len(ev_opps)} +EV, {len(cross_arbs)} cross-platform "
        f"across {len(markets)} markets"
    )

    alerts.send_scanner_status(
        events_scanned=0,
        markets_scanned=len(markets),
        arb_count=len(all_arbs) + len(cross_arbs),
        ev_count=len(ev_opps),
        scan_duration=duration,
    )

    # ── Console Output ──
    total_opps = len(all_arbs) + len(ev_opps) + len(cross_arbs)

    if total_opps:
        print("\n" + "=" * 70)
        print(f"  🎯 OPPORTUNITIES FOUND: {total_opps}")
        print("=" * 70)

        for opp in all_arbs:
            print(f"\n  [{opp.arb_type.upper()}] {opp.event_title}")
            print(f"  Edge: ${opp.edge:.4f} ({opp.edge_pct}) | Max profit: ${opp.max_profit:.2f}")
            for c in opp.contracts:
                print(f"    → {c['side'].upper()} {c['ticker']} @ ${c['price']:.2f} ({c['size_available']:.0f} avail)")

        for opp in ev_opps:
            print(f"\n  [+EV WEATHER] {opp.event_title}")
            print(f"  {opp.side.upper()} @ ${opp.market_price:.2f} | Model: {opp.model_prob*100:.0f}% | EV: {opp.ev_pct}")

        for arb in cross_arbs:
            print(f"\n  [CROSS-PLATFORM] {arb.pair.kalshi_title}")
            print(f"  {arb.description}")
            print(f"  Match confidence: {arb.pair.match_score:.0%}")

        print("\n" + "=" * 70 + "\n")
    else:
        print(f"\n  No opportunities found ({duration:.1f}s)\n")

    return {
        "markets_scanned": len(markets),
        "arbs": len(all_arbs),
        "ev_opps": len(ev_opps),
        "cross_arbs": len(cross_arbs),
        "duration": duration,
    }


def main():
    parser = argparse.ArgumentParser(description="Kalshi Edge Scanner")
    parser.add_argument("--once", action="store_true", help="Run a single scan and exit")
    parser.add_argument("--execute", action="store_true", help="Enable order execution")
    parser.add_argument("--dry-run", action="store_true", help="Log orders but don't place them")
    parser.add_argument("--interval", type=int, default=None, help="Override poll interval (seconds)")
    parser.add_argument("--min-edge", type=float, default=None, help="Override minimum arb edge ($)")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")

    # Scan mode flags
    parser.add_argument("--arb", action="store_true", help="Scan for bracket + yes/no arb")
    parser.add_argument("--weather", action="store_true", help="Scan weather markets for +EV")
    parser.add_argument("--cross", action="store_true", help="Scan cross-platform arb (Kalshi vs Polymarket)")
    parser.add_argument("--all", action="store_true", help="Run all scan types (default)")

    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    # Determine scan modes
    modes = set()
    if args.arb:
        modes.add("arb")
    if args.weather:
        modes.add("weather")
    if args.cross:
        modes.add("cross")
    if args.all or not modes:
        modes = {"arb", "weather", "cross"}

    # Load config
    kalshi_config, discord_config, scanner_config = load_config()

    if args.interval:
        scanner_config.poll_interval = args.interval
    if args.min_edge:
        scanner_config.min_arb_edge = args.min_edge

    # Initialize core components
    client = KalshiClient(kalshi_config)
    detector = ArbDetector(
        client,
        min_edge=scanner_config.min_arb_edge,
        min_liquidity=scanner_config.min_liquidity,
    )
    scanner = MultiEventScanner(client, detector)
    alerts = DiscordAlerts(discord_config)

    # Initialize optional scanners based on mode
    weather_scanner = None
    if "weather" in modes:
        weather_scanner = WeatherEVScanner(
            client, detector,
            min_ev=scanner_config.min_ev_threshold,
        )

    cross_scanner = None
    if "cross" in modes:
        cross_scanner = CrossPlatformScanner(
            client,
            min_match_score=0.60,
            min_edge=scanner_config.min_arb_edge,
        )

    executor = None
    if args.execute:
        executor = Executor(
            client,
            alerts=alerts,
            dry_run=args.dry_run,
        )
        mode_str = "DRY RUN" if args.dry_run else "⚠️  LIVE"
        logger.info(f"Execution mode: {mode_str}")

    # Banner
    print("\n" + "=" * 70)
    print("  ⚡ KALSHI EDGE SCANNER")
    print(f"  API: {kalshi_config.active_url}")
    print(f"  Scan modes: {', '.join(sorted(modes))}")
    print(f"  Min edge: ${scanner_config.min_arb_edge:.4f}")
    print(f"  Min liquidity: {scanner_config.min_liquidity} contracts")
    print(f"  Poll interval: {scanner_config.poll_interval}s")
    print(f"  Discord alerts: {'✅' if discord_config.arb_webhook_url else '❌ Not configured'}")
    exec_label = (
        "Enabled (DRY RUN)" if args.execute and args.dry_run
        else "Enabled (LIVE)" if args.execute
        else "Disabled (alert only)"
    )
    print(f"  Execution: {exec_label}")
    print("=" * 70 + "\n")

    if args.once:
        run_scan(
            scanner, alerts, executor, scanner_config,
            weather_scanner, cross_scanner, modes,
        )
        return

    # Continuous loop
    logger.info(f"Starting continuous scan loop (every {scanner_config.poll_interval}s)...")

    while _running:
        try:
            run_scan(
                scanner, alerts, executor, scanner_config,
                weather_scanner, cross_scanner, modes,
            )
        except Exception as e:
            logger.error(f"Scan cycle failed: {e}", exc_info=True)
            alerts.send_error(str(e))

        for _ in range(scanner_config.poll_interval):
            if not _running:
                break
            time.sleep(1)

    logger.info("Scanner shut down cleanly.")


if __name__ == "__main__":
    main()
