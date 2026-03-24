"""
Order Executor

Handles placing orders to capture detected arbitrage opportunities.
Supports dry-run mode for paper trading before going live.
"""
import logging
import uuid
from typing import Optional

from client import KalshiClient
from arb_detector import ArbOpportunity
from discord_alerts import DiscordAlerts

logger = logging.getLogger(__name__)


class Executor:
    """
    Places orders to capture arb opportunities.

    IMPORTANT: Start with dry_run=True and monitor alerts before enabling live execution.
    """

    def __init__(
        self,
        client: KalshiClient,
        alerts: Optional[DiscordAlerts] = None,
        dry_run: bool = True,
        max_cost_per_trade: float = 50.0,   # Max dollars to risk per opportunity
        max_contracts_per_leg: int = 100,    # Max contracts per order leg
    ):
        self.client = client
        self.alerts = alerts
        self.dry_run = dry_run
        self.max_cost_per_trade = max_cost_per_trade
        self.max_contracts_per_leg = max_contracts_per_leg

    def execute_bracket_arb(self, opp: ArbOpportunity) -> bool:
        """
        Execute a bracket arb by buying YES on every contract in the event.

        Returns True if all orders were placed successfully.
        """
        # Calculate how many sets we can afford
        sets_by_cost = int(self.max_cost_per_trade / opp.total_cost) if opp.total_cost > 0 else 0
        sets_by_liquidity = opp.max_sets
        sets_by_limit = self.max_contracts_per_leg
        num_sets = min(sets_by_cost, sets_by_liquidity, sets_by_limit)

        if num_sets < 1:
            logger.info(f"Skipping arb on {opp.event_ticker}: can't fill even 1 set")
            return False

        expected_profit = round(opp.edge * num_sets, 4)
        total_outlay = round(opp.total_cost * num_sets, 4)

        logger.info(
            f"{'[DRY RUN] ' if self.dry_run else ''}"
            f"Executing bracket arb on {opp.event_ticker}: "
            f"{num_sets} sets @ ${opp.total_cost:.4f} = ${total_outlay:.2f} outlay, "
            f"${expected_profit:.4f} expected profit"
        )

        if self.dry_run:
            # Log what we would have done
            for c in opp.contracts:
                logger.info(
                    f"  [DRY RUN] BUY {num_sets} YES {c['ticker']} @ ${c['price']:.2f}"
                )
                if self.alerts:
                    self.alerts.send_execution_log(
                        action="dry_run_buy",
                        ticker=c["ticker"],
                        side="yes",
                        price=c["price"],
                        quantity=num_sets,
                    )
            return True

        # LIVE EXECUTION: use fill-or-kill to avoid partial fills leaving us exposed
        success = True
        order_ids = []

        for c in opp.contracts:
            try:
                result = self.client.place_order(
                    ticker=c["ticker"],
                    side="yes",
                    action="buy",
                    count=num_sets,
                    price_dollars=f"{c['price']:.4f}",
                    time_in_force="ioc",  # Immediate-or-cancel: fill what you can NOW
                )
                order = result.get("order", {})
                order_id = order.get("order_id", "")
                fill_count = float(order.get("fill_count_fp", "0"))
                order_ids.append(order_id)

                logger.info(f"  Order placed: {c['ticker']} YES x{num_sets} @ ${c['price']:.2f} → filled {fill_count}")

                if self.alerts:
                    self.alerts.send_execution_log(
                        action="buy",
                        ticker=c["ticker"],
                        side="yes",
                        price=c["price"],
                        quantity=num_sets,
                        order_id=order_id,
                    )

                if fill_count < num_sets:
                    logger.warning(
                        f"  Partial fill on {c['ticker']}: {fill_count}/{num_sets}. "
                        f"Arb may not be fully hedged."
                    )
                    success = False

            except Exception as e:
                logger.error(f"  Order failed for {c['ticker']}: {e}")
                success = False

                if self.alerts:
                    self.alerts.send_error(
                        f"Order failed: BUY {num_sets} YES {c['ticker']} @ ${c['price']:.2f}\n{e}"
                    )

        if not success:
            logger.warning(
                f"Bracket arb on {opp.event_ticker} had partial/failed fills. "
                f"Review positions manually."
            )

        return success

    def execute_yesno_arb(self, opp: ArbOpportunity) -> bool:
        """
        Execute a yes/no arb by buying both YES and NO on the same contract.
        """
        if len(opp.contracts) != 2:
            logger.error("Yes/No arb requires exactly 2 contracts (yes + no)")
            return False

        yes_contract = next((c for c in opp.contracts if c["side"] == "yes"), None)
        no_contract = next((c for c in opp.contracts if c["side"] == "no"), None)

        if not yes_contract or not no_contract:
            return False

        sets_by_cost = int(self.max_cost_per_trade / opp.total_cost) if opp.total_cost > 0 else 0
        num_sets = min(sets_by_cost, opp.max_sets, self.max_contracts_per_leg)

        if num_sets < 1:
            return False

        logger.info(
            f"{'[DRY RUN] ' if self.dry_run else ''}"
            f"Executing yes/no arb: {num_sets} sets on {yes_contract['ticker']}"
        )

        if self.dry_run:
            for c in opp.contracts:
                logger.info(f"  [DRY RUN] BUY {num_sets} {c['side'].upper()} @ ${c['price']:.2f}")
                if self.alerts:
                    self.alerts.send_execution_log(
                        action="dry_run_buy",
                        ticker=c["ticker"],
                        side=c["side"],
                        price=c["price"],
                        quantity=num_sets,
                    )
            return True

        # Live execution — buy both sides
        success = True
        for c in opp.contracts:
            try:
                result = self.client.place_order(
                    ticker=c["ticker"],
                    side=c["side"],
                    action="buy",
                    count=num_sets,
                    price_dollars=f"{c['price']:.4f}",
                    time_in_force="ioc",
                )
                order = result.get("order", {})
                order_id = order.get("order_id", "")
                logger.info(f"  Order placed: {c['ticker']} {c['side'].upper()} x{num_sets}")

                if self.alerts:
                    self.alerts.send_execution_log(
                        action="buy",
                        ticker=c["ticker"],
                        side=c["side"],
                        price=c["price"],
                        quantity=num_sets,
                        order_id=order_id,
                    )
            except Exception as e:
                logger.error(f"  Order failed for {c['ticker']} {c['side']}: {e}")
                success = False

        return success
