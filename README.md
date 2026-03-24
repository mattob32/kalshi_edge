# ⚡ Kalshi Edge Scanner

Real-time arbitrage and +EV detection for [Kalshi](https://kalshi.com) prediction markets, with Discord alerts. Includes weather forecasting models and cross-platform arbitrage against Polymarket.

## What It Does

Three types of edge detection running in parallel:

### 1. Arbitrage (Guaranteed Profit)
- **Bracket Arb** — When a multi-outcome event (e.g., "What will the high temp be?") has brackets whose YES prices sum to less than $1.00, buying all brackets guarantees profit.
- **Yes/No Arb** — When buying both YES and NO on a single contract costs less than $1.00.

### 2. Weather +EV (Model-Based Edge)
Uses **31-member GFS ensemble forecasts** from Open-Meteo to estimate the true probability of temperature outcomes, then compares to Kalshi market prices. When the model says 70% and the market says 55%, that's a +EV bet.

Covers all Kalshi weather cities: NYC, Chicago, Miami, LA, Denver, and Austin.

### 3. Cross-Platform Arb (Kalshi vs Polymarket)
Fuzzy-matches equivalent markets between Kalshi and Polymarket, then checks if buying opposite sides on different platforms locks in profit (e.g., YES on Kalshi + NO on Polymarket < $1.00).

## Architecture

```
main.py               ← Entry point: scan loop, CLI flags, .env loader
├── client.py          ← Kalshi API client (REST + RSA-PSS auth)
├── arb_detector.py    ← Bracket arb + yes/no arb + EV detection logic
├── weather_model.py   ← GFS ensemble forecasts → +EV weather signals
├── cross_platform.py  ← Polymarket API client + market matching + cross-arb
├── discord_alerts.py  ← Discord webhook embeds (arb, +EV, scanner status)
├── executor.py        ← Order placement (dry-run or live)
├── config.py          ← All settings from env vars
└── validate.py        ← Quick test against live Kalshi public API
```

## Quick Start

### 1. Install

```bash
pip install -r requirements.txt
```

Only two dependencies: `requests` and `cryptography`.

### 2. Configure

```bash
cp .env.example .env
# Edit .env with your Discord webhook URLs
# Kalshi API key is optional for scanning (public endpoints work without auth)
```

**Discord webhooks:** Server Settings → Integrations → Webhooks. Create one per channel:
- `#arb-alerts` — arbitrage opportunities (bracket, yes/no, cross-platform)
- `#plus-ev-signals` — weather +EV signals
- `#execution-log` — order execution logs
- `#market-scanner` — scan status updates

### 3. Run

```bash
# Validate API connectivity:
python validate.py

# Single full scan:
python main.py --once

# Only weather +EV:
python main.py --once --weather

# Only arb detection:
python main.py --once --arb

# Only cross-platform:
python main.py --once --cross

# Continuous scanning (all modes):
python main.py

# With verbose logging:
python main.py -v

# With execution (dry run first!):
python main.py --execute --dry-run

# Override settings:
python main.py --min-edge 0.01 --interval 30
```

### Standalone Scanners

Each scanner module also runs independently:

```bash
# Weather +EV scan for Austin only:
python weather_model.py AUS

# Weather +EV scan for all cities:
python weather_model.py

# Cross-platform arb scan:
python cross_platform.py
```

## How the Math Works

### Bracket Arb

Kalshi's orderbook returns YES bids and NO bids. There are no explicit asks — a NO bid at $0.40 is equivalent to a YES ask at $0.60:

```
Best YES ask = 1.00 - Best NO bid
```

For a bracket event with 5 temperature ranges:
```
55-57°F: YES ask = $0.05
58-60°F: YES ask = $0.15
61-63°F: YES ask = $0.45
64-66°F: YES ask = $0.25
67°F+:   YES ask = $0.08
─────────────────────────────
Total cost:         $0.98
Guaranteed payout:  $1.00
Edge per set:       $0.02 (2.04%)
```

### Weather +EV

The GFS model runs 31 slightly different simulations of tomorrow's weather. Each "ensemble member" produces a temperature forecast. The fraction that exceed a given threshold IS the probability:

```
Market: "Will NYC high be 75°F or above?"
Market price: $0.52 (implies 52% probability)

GFS Ensemble: 22 of 31 members forecast ≥ 75°F
Model probability: 22/31 = 71%

EV = (0.71 × $1.00) - $0.52 = +$0.19 per contract
That's a +36.5% edge.
```

### Cross-Platform Arb

When the same event exists on both Kalshi and Polymarket:
```
"Will Fed cut rates in June?"
  Kalshi YES ask:    $0.42
  Polymarket NO ask: $0.55
  ────────────────────────
  Total cost: $0.97
  Edge:       $0.03 (guaranteed)
```

Buy YES on Kalshi + NO on Polymarket. One side always pays $1.00.

### Fee Considerations

As of 2026, Kalshi charges **0% trading fees**, making even small edges viable. Polymarket also has zero taker fees on most markets.

## Configuration Reference

All settings can be set via environment variables or `.env` file:

| Variable | Default | Description |
|---|---|---|
| `KALSHI_API_KEY_ID` | — | Your Kalshi API key ID (for authenticated endpoints) |
| `KALSHI_PRIVATE_KEY_PATH` | — | Path to RSA private key `.pem` file |
| `KALSHI_USE_DEMO` | `false` | Use demo environment for testing |
| `DISCORD_ARB_WEBHOOK` | — | Webhook URL for #arb-alerts |
| `DISCORD_EV_WEBHOOK` | — | Webhook URL for #plus-ev-signals |
| `DISCORD_LOG_WEBHOOK` | — | Webhook URL for #execution-log |
| `DISCORD_SCANNER_WEBHOOK` | — | Webhook URL for #market-scanner |
| `MIN_ARB_EDGE` | `0.005` | Min edge in dollars to trigger arb alert |
| `MIN_EV_THRESHOLD` | `0.03` | Min EV ratio to trigger +EV alert |
| `MIN_LIQUIDITY` | `5.0` | Min contracts available at price |
| `POLL_INTERVAL` | `15` | Seconds between scan cycles |

## Weather Market Tickers

| Series | City | NWS Station |
|---|---|---|
| `KXHIGHNY` | New York City | Central Park |
| `KXHIGHCHI` | Chicago | Midway Airport |
| `KXHIGHMIA` | Miami | International Airport |
| `KXHIGHLAX` | Los Angeles | LAX |
| `KXHIGHDEN` | Denver | DIA |
| `KXHIGHAUS` | Austin | Bergstrom Airport |

## Important Notes

- **Start with `--once`** to verify connectivity before running continuously
- **Use `--dry-run`** before enabling live execution
- **Weather +EV is not guaranteed profit** — it's a statistical edge that plays out over many bets. Individual trades can lose. The ensemble model has known biases (tends to underpredict extremes).
- **Cross-platform matching uses fuzzy text matching** — always review the match confidence score. Anything below ~75% should be manually verified.
- **Liquidity matters** — the scanner filters for minimum size at each price level. Check the "avail" numbers in alerts.
- **Rate limits** — Kalshi has tiered rate limits. Default 15-second polling is conservative. Open-Meteo rate limits are generous but cache ensemble data per city/day regardless.

## Extending

### Adding More +EV Models

The `arb_detector.py` has a generic `scan_ev()` method. Build a model for any category:

```python
# Example: use FRED API for economic data markets
from your_model import get_cpi_probability
prob = get_cpi_probability(market)
opp = detector.scan_ev(market, model_prob_yes=prob)
```

Good signal sources:
- **Weather**: NOAA/NWS, Open-Meteo (already built)
- **Economic**: FRED API for CPI, jobs, GDP
- **Polling**: FiveThirtyEight, RCP for political markets
- **Sports**: Odds APIs for game outcome markets

### Adding More Platforms

The `cross_platform.py` is structured to make adding new platforms straightforward. Implement a client with `get_markets()` and `get_price()` methods, then add it to the scanner's matching logic.
