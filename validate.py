"""
Quick validation script — tests the scanner against live Kalshi public data.
No API key needed (uses public endpoints only).

Usage:
    python validate.py
"""
import sys
import os

# Add project root to path
sys.path.insert(0, os.path.dirname(__file__))

from client import KalshiClient, Orderbook
from arb_detector import ArbDetector, MultiEventScanner
from config import KalshiConfig


def main():
    print("=" * 70)
    print("  Kalshi Edge Scanner — Validation Test")
    print("=" * 70)

    # Connect to public API (no auth needed for market data)
    config = KalshiConfig()
    client = KalshiClient(config)

    # ── Test 1: Fetch markets ──
    print("\n[1] Fetching open markets...")
    try:
        resp = client.get_markets(status="open", limit=10)
        markets = resp.get("markets", [])
        print(f"    ✅ Got {len(markets)} markets")
        if markets:
            m = markets[0]
            print(f"    Sample: {m.get('ticker')} — {m.get('title')}")
            print(f"    Event: {m.get('event_ticker')} | Volume: {m.get('volume_fp', 0)}")
    except Exception as e:
        print(f"    ❌ Failed: {e}")
        return

    # ── Test 2: Fetch events with nested markets ──
    print("\n[2] Fetching open events with nested markets...")
    try:
        resp = client.get_events(status="open", with_nested_markets=True, limit=5)
        events = resp.get("events", [])
        print(f"    ✅ Got {len(events)} events")

        # Find a multi-market event for testing
        multi = [e for e in events if len(e.get("markets", [])) >= 2]
        if multi:
            ev = multi[0]
            mkt_count = len(ev.get("markets", []))
            print(f"    Multi-market event: {ev.get('title')} ({mkt_count} markets)")
        else:
            print(f"    No multi-market events in first batch")
    except Exception as e:
        print(f"    ❌ Failed: {e}")
        return

    # ── Test 3: Fetch orderbook ──
    print("\n[3] Fetching orderbook...")
    if markets:
        ticker = markets[0].get("ticker", "")
        try:
            book = client.get_orderbook(ticker)
            print(f"    ✅ Orderbook for {ticker}:")
            print(f"    YES bids: {len(book.yes_bids)} levels")
            print(f"    NO bids:  {len(book.no_bids)} levels")
            if book.best_yes_bid is not None:
                print(f"    Best YES bid: ${book.best_yes_bid:.2f}")
            if book.best_no_bid is not None:
                print(f"    Best NO bid:  ${book.best_no_bid:.2f}")
            if book.best_yes_ask is not None:
                print(f"    Best YES ask: ${book.best_yes_ask:.2f} (= 1 - best NO bid)")
            if book.best_no_ask is not None:
                print(f"    Best NO ask:  ${book.best_no_ask:.2f} (= 1 - best YES bid)")
        except Exception as e:
            print(f"    ❌ Failed: {e}")

    # ── Test 4: Bracket arb scan on sample event ──
    print("\n[4] Testing bracket arb detection...")
    if multi:
        detector = ArbDetector(client, min_edge=0.001, min_liquidity=1.0)
        ev = multi[0]
        try:
            opp = detector.scan_bracket_arb(ev)
            if opp:
                print(f"    🎯 ARB FOUND: {opp.event_title}")
                print(f"    Edge: ${opp.edge:.4f} ({opp.edge_pct})")
                print(f"    Max profit: ${opp.max_profit:.2f}")
                for c in opp.contracts:
                    print(f"      {c['side'].upper()} {c['ticker']} @ ${c['price']:.2f}")
            else:
                # Show what we calculated anyway
                market_list = ev.get("markets", [])
                open_markets = [m for m in market_list if m.get("status") == "open"]
                total = 0.0
                print(f"    No arb on {ev.get('title')} ({len(open_markets)} open markets)")
                for m in open_markets[:8]:
                    try:
                        b = client.get_orderbook(m["ticker"])
                        ask = b.best_yes_ask
                        if ask is not None:
                            total += ask
                            print(f"      {m['ticker']}: YES ask = ${ask:.2f}")
                        else:
                            print(f"      {m['ticker']}: no liquidity")
                    except:
                        pass
                if total > 0:
                    print(f"    Sum of YES asks (partial): ${total:.4f}")
                    print(f"    {'→ ARB EXISTS' if total < 1.0 else '→ No arb (sum >= $1.00)'}")
        except Exception as e:
            print(f"    ❌ Error: {e}")
    else:
        print("    Skipped — no multi-market events found")

    # ── Test 5: Count all multi-market events ──
    print("\n[5] Counting all multi-market events (paginated)...")
    try:
        all_events = client.get_all_events_paginated(status="open", with_nested_markets=True)
        multi_events = [e for e in all_events if len(e.get("markets", [])) >= 2]
        total_markets = sum(len(e.get("markets", [])) for e in multi_events)
        print(f"    ✅ {len(all_events)} total events, {len(multi_events)} with 2+ markets")
        print(f"    {total_markets} total markets across multi-market events")
        print(f"    These are your bracket arb candidates.")

        # Show top events by market count
        multi_events.sort(key=lambda e: len(e.get("markets", [])), reverse=True)
        print(f"\n    Top bracket events by market count:")
        for ev in multi_events[:5]:
            mkts = len(ev.get("markets", []))
            print(f"      {mkts:3d} markets — {ev.get('title', '?')[:60]}")
    except Exception as e:
        print(f"    ❌ Failed: {e}")

    print("\n" + "=" * 70)
    print("  Validation complete. Run `python main.py --once` for a full scan.")
    print("=" * 70 + "\n")


if __name__ == "__main__":
    main()
