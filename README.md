# NSE/BSE Hybrid Trader (`nse-bse-hybrid-trader`) — v2.0.0

**A deterministic quantitative screening, risk-gating, and execution-staging engine for Indian equity swing and intraday traders.**

Built on a **zero-dependency Python 3.10+ standard-library core**, `nse-bse-hybrid-trader` pairs structured market frameworks with exact 2026 Indian statutory tax & DP-charge math, bootstrapped Monte Carlo probability ranking, and natural-language AI assistant workflows.

> [!CAUTION]
> **EDUCATIONAL & WORKFLOW SOFTWARE — TRADE AT YOUR OWN RISK.**
>
> This repository is **not** SEBI-registered financial, investment, tax, or legal advice. Trading equities carries substantial risk of capital loss. The author and contributors accept **zero liability** for financial losses, data delays, slippage, circuit locks, or live orders. Paper trading (`--paper`) is the default; review all tax/broker configs before live execution.

---

## Why This Exists (Product Architecture)

Most retail trading scripts fail in Indian equities for three reasons: they ignore **market regime**, they ignore **2026 STT + DP-charge drag on smaller accounts**, and they lack **deterministic position sizing**. `nse-bse-hybrid-trader` separates qualitative AI analysis from hard mathematical enforcement:

```text
┌────────────────────────────────────────────────────────────────────────────┐
│  1. MARKET REGIME & ELIGIBLE EQUITY POOLS                                  │
│     • NIFTY 50 vs EMA(50/200) + India VIX -> RISK-ON / CAUTION / DEFENSIVE │
│     • Watchlists: Nifty 50, Next 50, 100, Midcap 150, 250, 500, or Custom  │
└───────────────────────────────────────┬────────────────────────────────────┘
                                        ▼
┌────────────────────────────────────────────────────────────────────────────┐
│  2. MODULAR EQUITY STRATEGIES (CHOOSE YOUR STYLE)                          │
│     • Option 1: Delivery Swing Gate (Trend + Normalized MACD + 21D RS)     │
│     • Option 2: Strict Institutional Breakout (--strict: ADX>=25, 10Cr+)   │
│     • Option 3: Cloud Technical & Smart Money Concepts (SMC) Scanner       │
│     • Option 4: Intraday 15m Opening Range Breakout (ORB) & VWAP           │
└───────────────────────────────────────┬────────────────────────────────────┘
                                        ▼
┌────────────────────────────────────────────────────────────────────────────┐
│  3. PROBABILITY, FEE-ADJUSTED SIZING & NEWS GATES                          │
│     • 20D Historical Bootstrap Monte Carlo (Confidence & Ranking Score)    │
│     • Broker-Exact 2026 Tax + DP Risk Gate (Dhan, Angel One, Zerodha, etc.)│
│     • Live Capital Net R:R Enforcement (NRR >= 1.50 on deployed position)  │
│     • 7-Day NSE/BSE News & Regulatory Flag Check                           │
└───────────────────────────────────────┬────────────────────────────────────┘
                                        ▼
┌────────────────────────────────────────────────────────────────────────────┐
│  4. EXECUTION STAGING & MONITORING                                         │
│     • SQLite Paper Ledger / Broker REST Bridge (broker_bridge.py)          │
│     • Live Price & 15:10 IST Auto-Squareoff Alerts (nse_alerts.py)         │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## Modular Strategy Options (Choose What Fits Your Trade)

Instead of forcing one rigid workflow, the toolkit offers **4 independent equity strategy options** you can run standalone or combine:

### Option 1 — Delivery Swing Gate (`swing_gate.py`)
Built for **1–4 week equity delivery swings**, engineered to protect both standard and smaller accounts from hidden DP-charge drag and late-stage chasing:
- **Market Regime Guard:** Checks `NIFTY 50` vs `EMA(50/200)` and `India VIX`; locks entries to `CASH / WAIT` in a `DEFENSIVE` regime.
- **Trend & Momentum:** `Close > EMA(200)`, `EMA(20) > EMA(50)`, `ADX(14) >= 20`, and price-normalized MACD difference `(MACD - Signal) / Close >= -0.002`.
- **Relative Strength (`21D%`):** Requires `Stock 21D Return >= Nifty 50 21D Return`.
- **Action Buckets:**
  - **`BUY` (`RSI 45–68`):** Clean uptrend + positive RS; ready for market/limit entry.
  - **`BUY (DIP)` (`RSI > 68`):** Extended momentum leaders paired with an automated `GTT_BID` (`EMA20` / Smart Money Equilibrium).
- **Fee-Adjusted Sizing:** Enforces `NRR >= 1.50` directly on your actual `--live-capital` (e.g. `Rs. 8,000` split across 1–2 stocks) as well as `--capital` (`Rs. 1,00,000`) reference sizing.

### Option 2 — Strict Institutional Breakout (`swing_gate.py --strict`)
Tightens Option 1 with institutional liquidity and trend-strength gates for high-conviction breakouts:
- **`ADX(14) >= 25`**
- **`Daily Turnover (Close × Volume) >= Rs. 10 Cr`**
- **`RVOL >= 1.2x`** (vs 14-day average volume)

### Option 3 — Cloud Technical & SMC Scanner (`scan_watchlist.py`)
Lightweight screening across any pool or custom file using TradingView's cloud indicator engine (`0%` local CPU):
- **`--strategy technical`:** Fast multi-indicator consensus (`RSI`, `MACD`, `ADX`, `EMA200`, `VWAP`, Pivots).
- **`--strategy smc`:** Smart Money Concepts (`DISCOUNT` vs `PREMIUM` dealing range, Order Blocks, Fair Value Gaps, Equilibrium).

### Option 4 — Intraday 15m ORB & VWAP (`scripts/nse_scanner.py` / `run_all.py`)
For active **09:15–15:30 IST** equity intraday sessions:
- Scans 15-minute Opening Range Breakouts (`ORH`/`ORL`) with anchored VWAP control, spread-adjusted Monte Carlo replays, and `15:10 IST` square-off alerts (`nse_alerts.py`).

---

## Watchlist Menu (Eligible NSE Equity Pools)

All Nifty equity index pools are built-in and verified (including the Tata Motors demerger into **`TMPV`** in Nifty 50 and **`TMCV`** in Nifty Next 50):

| Watchlist / Pool | CLI Flag | File | Coverage |
| :--- | :--- | :--- | :--- |
| **Nifty 50** | `--pool nifty50` | `state/nifty50.txt` | Top 50 large-cap NSE equities (includes `TMPV`). |
| **Nifty Next 50** | `--pool niftynext50` | `state/niftynext50.txt` | Next 50 large-cap equities (includes `TMCV`). |
| **Nifty 100** | `--pool nifty100` | `state/nifty100.txt` | Combined Nifty 50 + Nifty Next 50 (100 equities). |
| **Nifty Midcap 150** | `--pool midcap150` | `state/niftymidcap150.txt` | All 150 NSE mid-cap index constituents. |
| **Nifty LargeMidcap 250** | `--pool nifty250` | `state/nifty250.txt` | Top 250 large- and mid-cap NSE equities. |
| **Nifty 500** | `--pool nifty500` | `state/nifty500.txt` | Broad 500-stock NSE equity universe. |
| **Custom Watchlist** | `--file state/watchlist.txt` | `state/watchlist.txt` *(local)* | Your personal ticker list (one symbol per line; `#` comments supported; kept local and never committed). |

---

## Broker Charges & DP Fees (`config/trading_rules.json`)

Every trade's Net Risk-Reward (`NRR`) and breakeven price automatically deducts **2026 Indian statutory taxes** (STT `0.1%` buy+sell on delivery / `0.025%` sell on intraday, Stamp Duty `0.015%` buy on delivery / `0.003%` on intraday, NSE Exchange Txn `0.00307%`, SEBI `0.0001%`, and `18%` GST) **plus** each broker's exact brokerage and DP sell fee:

| Broker | `--broker` | Equity Delivery Brokerage | Sell-Side DP Charge (incl. 18% GST) | Equity Intraday Brokerage |
| :--- | :--- | :--- | :--- | :--- |
| **Dhan** *(default)* | `dhan` | **`Rs. 0`** (Free) | **`Rs. 14.75`** (`Rs. 12.50 + GST`) | `min(Rs. 20, 0.03%)` |
| **Zerodha** | `zerodha` | **`Rs. 0`** (Free) | **`Rs. 15.34`** (`Rs. 13.00 + GST`) | `min(Rs. 20, 0.03%)` |
| **Angel One** | `angel_one` | `min(Rs. 20, 0.1%)` (min `Rs. 5`) | **`Rs. 23.60`** (`Rs. 20.00 + GST`) | `min(Rs. 20, 0.1%)` (min `Rs. 5`) |
| **Upstox** | `upstox` | `Rs. 20` flat per order | **`Rs. 21.83`** (`Rs. 18.50 + GST`) | `min(Rs. 20, 0.1%)` |
| **Groww** | `groww` | `min(Rs. 20, 0.1%)` | **`Rs. 19.47`** (`Rs. 16.50 + GST`) | `min(Rs. 20, 0.1%)` |

*(Fyers, Kotak Neo, ICICI Breeze, and Shoonya are also configured in `config/trading_rules.json`.)*

---

## Use With Your AI Assistant (Natural-Language Workflows)

Because this skill is built for LLM agents (`SKILL.md` + deterministic scripts), **you don't need to memorize CLI flags**. Simply speak normally to your AI assistant:
- **Create or edit watchlists:** *"Add `TMPV`, `BEL`, and `NYKAA` to my watchlist and remove anything above Rs. 1,000."*
- **Run custom scans:** *"Scan Nifty Midcap 150 under Rs. 700 for 2–4 week swings on Dhan with my Rs. 8,000 capital."*
- **Research holdings & news:** *"Check my open stocks for 7-day news, support/resistance, and whether I should hold or trail my stop loss."*

---

## Quickstart CLI Commands

```powershell
# Option 1: Scan Nifty 250 under Rs. 1,000 (Delivery Swing Gate + 7-day news)
python swing_gate.py --pool nifty250 --max-price 1000 --pass-only

# Option 1: Scan Nifty Midcap 150 or Nifty 50
python swing_gate.py --pool midcap150 --pass-only
python swing_gate.py --pool nifty50 --pass-only

# Option 2: Strict Institutional Breakout mode under Rs. 700
python swing_gate.py --pool nifty250 --max-price 700 --pass-only --strict

# Option 3: Fast TradingView Cloud or SMC scan
python scan_watchlist.py --pool nifty50 --segment EQ_DELIVERY --filter BUY
python scan_watchlist.py --file state/watchlist.txt --strategy smc --filter BUY

# Option 4: Deep single-stock pipeline (Swing or Intraday)
python run_all.py GROWW --segment EQ_DELIVERY --mode SWING --capital 100000 --risk-pct 1.0 --broker dhan

# Interactive Beginner-Friendly Menu
python menu.py
```

---

## Version & How to Update

- **Current Version:** **`v2.0.0`** (tracked in `VERSION`).
- **How to Update Your Skill:**
  ```powershell
  git pull origin main
  ```
  *(Or download the latest release from GitHub and replace your local `indian-day-trader-skill` folder while keeping your local `state/watchlist.txt`.)*

---

## Contributing

Contributions are welcome! Bug fixes, new equity strategy modules, updated broker fee schedules, and test cases are open for community PRs:
1. Fork the repository and create a feature branch.
2. Run the automated verification suite (`py -m pytest tests/ -q`) and confirm all tests pass.
3. Open a Pull Request with a clear summary of your changes.
