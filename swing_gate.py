#!/usr/bin/env python3
"""
NSE/BSE Hybrid Trader -- Swing Gate for NSE/BSE Hybrid Trader (`swing_gate.py`).
Configured for Dhan EQ_DELIVERY (Rs. 0 brokerage + Rs. 14.75 flat DP + statutory taxes).

Rules:
  1. Market Regime Guard: NIFTY 50 vs EMA(50/200), India VIX, and Nifty 21D Return
  2. Core Uptrend: Close > EMA200, EMA20 > EMA50, ADX >= 20 (25 in --strict)
  3. Normalized MACD Diff: (MACD - Signal) / Close >= -0.002
  4. Relative Strength: Stock 21D Return > Nifty 21D Return
  5. Turnover (--strict): Daily Turnover >= Rs. 10 Cr and RVOL >= 1.2x
  6. Momentum Buckets: RSI <= 68 -> BUY (near LTP) | RSI > 68 -> BUY (DIP) with GTT_BID
  7. 20D Monte Carlo: Used as ranking/confidence score (not a hard blocker)
  8. Dhan Risk Gate: 1.0% risk on Rs. 1,00,000 reference capital + 8K live qty (1-2 trades)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from typing import Any

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if not os.path.isdir(SCRIPTS_DIR):
    SCRIPTS_DIR = os.path.join(REPO_ROOT, ".agents", "skills", "nse-bse-hybrid-trader", "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

DEFAULT_WATCHLIST = os.path.join(REPO_ROOT, "state", "watchlist.txt")


def load_symbols(symbols: list[str], file_path: str) -> list[str]:
    if symbols:
        raw = [s.strip().upper().replace(".NS", "").replace(".BO", "") for s in symbols if s.strip()]
    elif os.path.exists(file_path):
        raw = []
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                clean = line.strip().upper()
                if clean and not clean.startswith("#"):
                    raw.append(clean.split(",")[0].strip().replace(".NS", "").replace(".BO", ""))
    else:
        raw = ["NYKAA", "UNIONBANK", "ABCAPITAL"]

    seen: set[str] = set()
    out: list[str] = []
    for s in raw:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def fetch_tv_batch(symbols: list[str], timeframe: str = "1d", indicators: list[str] | None = None) -> dict[str, dict[str, Any]]:
    tv_map: dict[str, dict[str, Any]] = {}
    inds = indicators or ["RSI", "MACD", "MACD_SIGNAL", "ADX", "ATR", "EMA20", "EMA50", "EMA200", "VWAP"]
    for i in range(0, len(symbols), 30):
        chunk = symbols[i : i + 30]
        r = subprocess.run(
            [
                sys.executable, os.path.join(SCRIPTS_DIR, "tv_indicators.py"),
                "--symbol", *chunk, "--timeframe", timeframe,
                "--indicators", *inds,
                "--json",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO_ROOT,
        )
        if r.returncode == 0 and r.stdout.strip():
            for d in json.loads(r.stdout):
                sym = d.get("ticker", "").replace("NSE:", "").replace("BSE:", "")
                if sym:
                    tv_map[sym] = d
    return tv_map


def fetch_yahoo_stats(sym: str, is_index: bool = False) -> dict[str, Any]:
    """Fetch 21D return, turnover (Cr), and 14D RVOL from Yahoo Finance."""
    try:
        ticker = sym if is_index else f"{sym}.NS"
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}?range=2mo&interval=1d&includePrePost=false"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            res = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        pairs = [(float(c), float(v or 0.0)) for c, v in zip(q["close"], q["volume"]) if c is not None]
        if not pairs:
            return {"ret_21d": 0.0, "turnover_cr": 0.0, "rvol14": 1.0}
        c_now, v_now = pairs[-1]
        c_21 = pairs[-22][0] if len(pairs) >= 22 else pairs[0][0]
        ret_21d = round((c_now / c_21 - 1.0) * 100.0, 2) if c_21 > 0 else 0.0
        turnover_cr = round((c_now * v_now) / 1e7, 2)
        vols = [p[1] for p in pairs if p[1] > 0]
        if len(vols) >= 15:
            sma14 = sum(vols[-15:-1]) / 14.0
            rvol14 = round(vols[-1] / sma14, 2) if sma14 > 0 else 1.0
        else:
            rvol14 = 1.0
        return {"ret_21d": ret_21d, "turnover_cr": turnover_cr, "rvol14": rvol14}
    except Exception:
        return {"ret_21d": 0.0, "turnover_cr": 0.0, "rvol14": 1.0}


def fetch_market_regime() -> dict[str, Any]:
    """Check Nifty 50 trend, 21D return, and India VIX."""
    try:
        def _series(sym: str) -> list[float]:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d&includePrePost=false"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                res = json.loads(resp.read().decode("utf-8"))["chart"]["result"][0]
            return [float(c) for c in res["indicators"]["quote"][0]["close"] if c is not None]

        def _ema(vals: list[float], span: int) -> float:
            k = 2.0 / (span + 1.0)
            e = vals[0]
            for v in vals[1:]:
                e = v * k + e * (1.0 - k)
            return e

        nc = _series("%5ENSEI")
        vc = _series("%5EINDIAVIX")
        nifty, n_e50, n_e200 = nc[-1], _ema(nc, 50), _ema(nc, 200)
        nifty_ret21 = round((nc[-1] / nc[-22] - 1.0) * 100.0, 2) if len(nc) >= 22 else 0.0
        vix = vc[-1]
        if nifty > n_e50 and nifty > n_e200 and vix < 20.0:
            regime = "RISK-ON"
        elif nifty > n_e200 and vix < 24.0:
            regime = "CAUTION"
        else:
            regime = "DEFENSIVE"
        return {"regime": regime, "nifty": round(nifty, 2), "nifty_ret21": nifty_ret21, "vix": round(vix, 2)}
    except Exception:
        return {"regime": "UNKNOWN", "nifty": None, "nifty_ret21": 0.0, "vix": None}


def run_mc20(sym: str, entry: float, stop: float, target: float, broker: str) -> dict[str, Any]:
    r = subprocess.run(
        [
            sys.executable, os.path.join(SCRIPTS_DIR, "nse_timemachine.py"),
            "--symbol", sym, "--entry", str(entry), "--stop", str(stop), "--target", str(target),
            "--mode", "SWING", "--horizon", "20", "--segment", "EQ_DELIVERY", "--broker", broker, "--json",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO_ROOT,
    )
    if r.stdout.strip():
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            pass
    return {}


def run_risk_gate(sym: str, entry: float, stop: float, target: float, capital: float, risk_pct: float, broker: str) -> dict[str, Any]:
    r = subprocess.run(
        [
            sys.executable, os.path.join(SCRIPTS_DIR, "indian_risk_gate.py"),
            "--symbol", sym, "--capital", str(capital), "--risk-pct", str(risk_pct),
            "--entry", str(entry), "--stop", str(stop), "--target", str(target),
            "--segment", "EQ_DELIVERY", "--broker", broker, "--json",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO_ROOT,
    )
    if r.stdout.strip():
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            pass
    return {}


def run_smc(sym: str) -> dict[str, Any]:
    r = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, "nse_smc.py"), sym, "--timeframe", "1d", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO_ROOT,
    )
    if r.stdout.strip():
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            pass
    return {}


def fetch_news_batch(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch 7-day NSE news, flags, and F&O ban status for qualifying stocks."""
    if not symbols:
        return {}
    out: dict[str, dict[str, Any]] = {}
    r = subprocess.run(
        [sys.executable, os.path.join(SCRIPTS_DIR, "nse_news.py"), "--tickers", *symbols, "--hours", "168", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=REPO_ROOT,
    )
    if r.returncode == 0 and r.stdout.strip():
        try:
            data = json.loads(r.stdout)
            for t in data.get("tickers", []):
                sym = t.get("symbol", "")
                if sym:
                    items = t.get("items", [])
                    out[sym] = {
                        "flags": t.get("flags", []),
                        "in_fno_ban": bool(t.get("in_fno_ban", False)),
                        "headline": items[0].get("title", "") if items else "",
                    }
        except json.JSONDecodeError:
            pass
    return out


def analyze_symbol(
    sym: str,
    tv: dict[str, Any],
    capital: float,
    live_capital: float,
    risk_pct: float,
    broker: str,
    mkt: dict[str, Any],
    strict: bool = False,
) -> dict[str, Any]:
    ind = tv.get("indicators", {})
    ltp = round(float(tv.get("close") or 0.0), 2)
    atr = round(float(ind.get("ATR", {}).get("value") or (ltp * 0.03)), 2)
    rsi = round(float(ind.get("RSI", {}).get("value") or 50.0), 1)
    adx = round(float(ind.get("ADX", {}).get("value") or 0.0), 1)
    ema20 = round(float(ind.get("EMA20", {}).get("value") or ltp), 2)
    ema50 = round(float(ind.get("EMA50", {}).get("value") or ltp), 2)
    ema200 = round(float(ind.get("EMA200", {}).get("value") or ltp), 2)
    macd = float(ind.get("MACD", {}).get("value") or 0.0)
    macd_sig = float(ind.get("MACD_SIGNAL", {}).get("value") or 0.0)
    macd_diff = round(macd - macd_sig, 2)
    macd_norm = round((macd_diff / ltp) if ltp > 0 else 0.0, 5)

    ystats = fetch_yahoo_stats(sym)
    ret_21d = ystats["ret_21d"]
    turnover_cr = ystats["turnover_cr"]
    rvol14 = ystats["rvol14"]
    rs_ok = ret_21d >= float(mkt.get("nifty_ret21") or 0.0)

    entry = ltp
    stop = round(max(0.05, entry - 1.5 * atr), 2)
    target = round(entry + 3.0 * atr, 2)

    mc20 = run_mc20(sym, entry, stop, target, broker)
    rg = run_risk_gate(sym, entry, stop, target, capital, risk_pct, broker)

    rg_verdict = rg.get("verdict", "ERR")
    qty_1l = int(rg.get("qty") or 0)
    # Practical live qty for Rs. 8,000 capital (split max 2 trades = Rs. 4,000/stock, or 1 trade = Rs. 8,000)
    qty_8k_2tr = int((live_capital / 2.0) // ltp) if ltp > 0 else 0
    qty_8k_1tr = int(live_capital // ltp) if ltp > 0 else 0

    # Exact NRR >= 1.50 check on actual 8K_QTY (2-stock split = worst-case DP fee drag)
    from indian_risk_gate import calculate_indian_charges
    nrr_8k = 0.0
    if qty_8k_2tr > 0:
        gp_8k = qty_8k_2tr * (target - entry)
        gl_8k = qty_8k_2tr * (entry - stop)
        ch_t = calculate_indian_charges(qty_8k_2tr, entry, target, "buy", "EQ_DELIVERY", broker=broker)["total_charges"]
        ch_s = calculate_indian_charges(qty_8k_2tr, entry, stop, "buy", "EQ_DELIVERY", broker=broker)["total_charges"]
        net_p = gp_8k - ch_t
        net_l = gl_8k + ch_s
        nrr_8k = round(net_p / net_l, 2) if net_l > 0 else 0.0

    uptrend_ok = (ltp > ema200) and (ema20 > ema50)
    min_adx = 25.0 if strict else 20.0
    adx_ok = adx >= min_adx
    rsi_ok = 45.0 <= rsi <= 76.0
    macd_ok = macd_norm >= -0.002
    rg_ok = (rg_verdict == "PASS") and (nrr_8k >= 1.50)
    turnover_ok = (not strict) or (turnover_cr >= 10.0 and rvol14 >= 1.2)

    notes: list[str] = []
    if not uptrend_ok:
        notes.append("Below EMA200/50")
    if not adx_ok:
        notes.append(f"ADX {adx}<{int(min_adx)}")
    if not macd_ok:
        notes.append(f"MACD_N {macd_norm:+.4f}")
    if not rs_ok:
        notes.append(f"RS {ret_21d:+.1f}%<Nifty")
    if rg_verdict != "PASS":
        notes.append("RG BLOCK")
    elif nrr_8k < 1.50:
        notes.append(f"8K NRR {nrr_8k}<1.50 (DP drag)")
    if strict and not turnover_ok:
        notes.append(f"Turn {turnover_cr}Cr/{rvol14}x")

    smc_eq = ema20
    gtt_bid = ltp
    if rsi > 68.0:
        smc = run_smc(sym)
        dr = smc.get("dealing_range", {})
        smc_eq = float(dr.get("equilibrium") or ema20)
        gtt_bid = round(min(ltp * 0.985, max(ema20, smc_eq)), 2)
        notes.append(f"RSI {rsi} (GTT dip={gtt_bid})")

    if mkt.get("regime") == "DEFENSIVE":
        bucket = "CASH / WAIT"
    elif uptrend_ok and adx_ok and rsi_ok and macd_ok and rs_ok and rg_ok and turnover_ok:
        bucket = "BUY" if rsi <= 68.0 else "BUY (DIP)"
    else:
        bucket = "SKIP"

    mc_prob = mc20.get("target_first_resolved_pct", 0.0)
    mc_ev = mc20.get("avg_net_r") or 0.0
    # Rank score combining 20D MC EV, ADX trend strength, and RS outperformance
    rank_score = round((mc_ev * 100.0) + (adx * 0.4) + max(0.0, ret_21d - float(mkt.get("nifty_ret21") or 0.0)), 2)

    return {
        "symbol": sym,
        "bucket": bucket,
        "ltp": ltp,
        "gtt_bid": gtt_bid,
        "rsi14": rsi,
        "adx14": adx,
        "macd_diff": macd_diff,
        "macd_norm": macd_norm,
        "ret_21d": ret_21d,
        "turnover_cr": turnover_cr,
        "rvol14": rvol14,
        "atr14": atr,
        "ema20": ema20,
        "stop": stop,
        "target": target,
        "mc20_prob": mc_prob,
        "mc20_ev": mc_ev,
        "rank_score": rank_score,
        "risk_gate": rg_verdict,
        "qty_1l": qty_1l,
        "qty_8k": f"{qty_8k_2tr}-{qty_8k_1tr}",
        "net_rr": rg.get("net_rr", 0),
        "nrr_8k": nrr_8k,
        "charges_at_tgt": rg.get("charges_at_target", {}).get("total_charges", 0),
        "notes": ", ".join(notes) if notes else f"RS {ret_21d:+.1f}% > Nifty",
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="NSE/BSE Hybrid Trader -- Swing Gate (Dhan Delivery Edition)")
    p.add_argument("symbols", nargs="*", help="Optional symbols (defaults to state/watchlist.txt)")
    p.add_argument("--file", "-f", default=DEFAULT_WATCHLIST, help="Watchlist file path")
    p.add_argument(
        "--pool",
        choices=["watchlist", "nifty50", "niftynext50", "nifty100", "midcap150", "nifty250", "nifty500"],
        default=None,
        help="Built-in equity pool: watchlist, nifty50, niftynext50, nifty100, midcap150, nifty250, or nifty500",
    )
    p.add_argument("--max-price", type=float, default=0.0, help="Filter stocks under this INR price (e.g. 700 or 1000)")
    p.add_argument("--capital", type=float, default=100000.0, help="Reference capital in INR (default 100000)")
    p.add_argument("--live-capital", type=float, default=8000.0, help="Live deployed capital in INR (default 8000)")
    p.add_argument("--risk-pct", type=float, default=1.0, help="Risk %% per trade on reference capital (default 1.0)")
    p.add_argument("--broker", default="dhan", help="Broker profile (default dhan: Rs.0 delivery brok + Rs.14.75 DP)")
    p.add_argument("--pass-only", action="store_true", help="Show only BUY / BUY (DIP) setups")
    p.add_argument("--strict", action="store_true", help="Strict Institutional Breakout mode (ADX>=25, Turnover>=10Cr, RVOL>=1.2)")
    p.add_argument("--json", action="store_true", help="Output JSON for scripting/pipelines")
    args = p.parse_args()

    pool_files = {
        "nifty50": os.path.join(REPO_ROOT, "state", "nifty50.txt"),
        "niftynext50": os.path.join(REPO_ROOT, "state", "niftynext50.txt"),
        "nifty100": os.path.join(REPO_ROOT, "state", "nifty100.txt"),
        "midcap150": os.path.join(REPO_ROOT, "state", "niftymidcap150.txt"),
        "nifty250": os.path.join(REPO_ROOT, "state", "nifty250.txt"),
        "nifty500": os.path.join(REPO_ROOT, "state", "nifty500.txt"),
        "watchlist": DEFAULT_WATCHLIST,
    }
    file_to_use = pool_files.get(args.pool, args.file)

    mkt = fetch_market_regime()
    syms = load_symbols(args.symbols, file_to_use)
    tv_map = fetch_tv_batch(syms, timeframe="1d")

    fast_prefilter = len(syms) > 30
    min_adx = 25.0 if args.strict else 20.0
    filtered: list[tuple[str, dict[str, Any]]] = []
    for s in syms:
        tv = tv_map.get(s)
        if not tv:
            continue
        ltp = float(tv.get("close") or 0.0)
        if args.max_price > 0 and ltp > args.max_price:
            continue
        if fast_prefilter:
            ind = tv.get("indicators", {})
            e20 = float(ind.get("EMA20", {}).get("value") or 0.0)
            e50 = float(ind.get("EMA50", {}).get("value") or 0.0)
            e200 = float(ind.get("EMA200", {}).get("value") or 0.0)
            adx = float(ind.get("ADX", {}).get("value") or 0.0)
            rsi = float(ind.get("RSI", {}).get("value") or 50.0)
            if not (ltp > e200 and e20 > e50 and adx >= min_adx and 45.0 <= rsi <= 76.0):
                continue
        filtered.append((s, tv))

    results = [
        analyze_symbol(s, tv, args.capital, args.live_capital, args.risk_pct, args.broker, mkt, args.strict)
        for s, tv in filtered
    ]
    if args.pass_only:
        results = [r for r in results if r["bucket"] in ("BUY", "BUY (DIP)")]

    order = {"BUY": 0, "BUY (DIP)": 1, "CASH / WAIT": 2, "SKIP": 3}
    results.sort(key=lambda r: (order.get(r["bucket"], 9), -r["rank_score"]))

    news_syms = [r["symbol"] for r in results if r["bucket"] in ("BUY", "BUY (DIP)")]
    news_map = fetch_news_batch(news_syms)
    for r in results:
        nm = news_map.get(r["symbol"], {})
        r["news_flags"] = nm.get("flags", [])
        r["in_fno_ban"] = nm.get("in_fno_ban", False)
        r["headline"] = nm.get("headline", "")

    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    print(
        f"\nNSE/BSE HYBRID TRADER -- DHAN SWING GATE ({len(results)} stocks | Broker: {args.broker.upper()} Rs.0 Brok + Rs.14.75 DP"
        f" | Market: {mkt['regime']} Nifty {mkt['nifty']} [21D {mkt['nifty_ret21']:+.1f}%] | VIX {mkt['vix']})"
    )
    print("=" * 155)
    hdr = (
        f"{'BUCKET':<10} {'SYMBOL':<11} {'LTP':>7} {'ENTRY/GTT':>9} {'RSI':>5} {'ADX':>5} {'MACD_D':>7} "
        f"{'21D%':>6} {'MC20%':>6} {'1L_QTY':>6} {'8K_QTY':>7} {'NRR8K':>5} {'SL / TGT':<17} {'NOTES'}"
    )
    print(hdr)
    print("-" * 155)
    for r in results:
        ent = r["ltp"] if r["bucket"] == "BUY" else r["gtt_bid"]
        lvl = f"{r['stop']} / {r['target']}"
        print(
            f"{r['bucket']:<10} {r['symbol']:<11} {r['ltp']:>7.2f} {ent:>9.2f} {r['rsi14']:>5.1f} {r['adx14']:>5.1f} "
            f"{r['macd_diff']:>+7.2f} {r['ret_21d']:>+5.1f}% {r['mc20_prob']:>5.1f}% {r['qty_1l']:>6} {r['qty_8k']:>7} "
            f"{r['nrr_8k']:>5.2f} {lvl:<17} {r['notes']}"
        )
    print("=" * 155)
    if news_map:
        print("\n7-DAY NEWS & F&O BAN CHECK (Qualifying Picks):")
        for r in results:
            if r["symbol"] in news_map:
                ban = " [F&O BAN!]" if r["in_fno_ban"] else ""
                flg = ", ".join(r["news_flags"]) if r["news_flags"] else "Clean"
                hl = f" | {r['headline'][:95]}" if r["headline"] else ""
                print(f"  {r['symbol']:<11} [{flg}]{ban}{hl}")
    print(
        f"\nRules: Ref Rs.{args.capital:,.0f} ({args.risk_pct}% risk) | Live Rs.{args.live_capital:,.0f} (max 1-2 stocks; NRR8K >= 1.50 enforced on Rs.4k split) | "
        f"Exit full qty in 1 order (no partial sells on Dhan) | 12-Day Time Stop if < +1x ATR."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
