#!/usr/bin/env python3
"""
LuxAlgo Smart Money Concepts (SMC) Engine (`nse_smc.py`).
Standard library only. Designed for Indian NSE/BSE Equities, F&O & Indices.

Implements full LuxAlgo SMC Strategy specification:
  1. Smart Money Concepts market structure detection (BOS & CHoCH)
  2. Mode: "present" (active unmitigated structures) vs "historical"
  3. Confluence Filter: Enforces Discount buying, Premium selling & OB/FVG confluence
  4. Order Blocks: Max 3 Internal Order Blocks & Max 2 Swing Order Blocks
  5. Fair Value Gaps (FVG): 3-candle imbalance detection & mitigation tracking
  6. Premium & Discount Zones: 50% Equilibrium dealing range & OTE (Optimal Trade Entry)
  7. 2026 Statutory Indian Tax & Net R:R Integration (STT, GST 18%, Stamp Duty, SEBI turnover)

Usage:
  python scripts/nse_smc.py RELIANCE --timeframe 15m
  python scripts/nse_smc.py SBIN --timeframe 1d --mode present --confluence
  python scripts/nse_smc.py --pool nifty50 --timeframe 15m --filter BUY
  python scripts/nse_smc.py TATAMOTORS --offline-chart path/to/chart.json --json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

# Setup import path for scripts directory
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

# Try root directory if scripts is a subfolder
_ROOT_DIR = _SCRIPT_DIR.parent
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

import nse_common
from nse_common import (
    NSETraderError,
    extract_chart_result,
    fetch_yahoo_chart,
    normalize_symbol,
    read_offline_chart,
    round_tick,
)
from nse_data_loader import aggregate_5m_to_15m, parse_bars_from_chart
from nse_ui import UI, format_inr, format_pct, safe_print

try:
    import indian_risk_gate
except ImportError:
    indian_risk_gate = None


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------

@dataclass
class SwingPoint:
    index: int
    type: str  # "HIGH" or "LOW"
    price: float
    time: str
    date: str
    kind: str  # "SWING" or "INTERNAL"


@dataclass
class StructureBreak:
    index: int
    type: str  # "BOS" or "CHOCH"
    direction: str  # "BULLISH" or "BEARISH"
    broken_level: float
    breakout_price: float
    time: str
    date: str
    kind: str  # "SWING" or "INTERNAL"


@dataclass
class OrderBlock:
    index: int
    sb_index: int
    type: str  # "BULLISH" or "BEARISH"
    kind: str  # "SWING" or "INTERNAL"
    top: float
    bottom: float
    mid: float  # 50% midpoint
    open_p: float
    close_p: float
    volume: float
    time: str
    date: str
    tested: bool = False
    mitigated: bool = False
    mitigated_by_index: int | None = None
    mitigated_price: float | None = None
    mitigated_time: str | None = None


@dataclass
class FairValueGap:
    index: int  # candle 3 index
    type: str  # "BULLISH" or "BEARISH"
    top: float
    bottom: float
    mid: float  # Consequent Encroachment (50%)
    size: float
    size_pct: float
    time: str
    date: str
    mitigated: bool = False
    mitigated_by_index: int | None = None
    mitigated_time: str | None = None


@dataclass
class DealingRange:
    swing_high: float
    swing_low: float
    range_size: float
    equilibrium: float  # 50% line
    premium_zone: tuple[float, float]  # (EQ, High)
    discount_zone: tuple[float, float]  # (Low, EQ)
    ote_zone: tuple[float, float]  # Optimal Trade Entry (61.8% to 78.6% retracement)
    current_price: float
    current_zone: str  # "DISCOUNT", "PREMIUM", or "EQUILIBRIUM"
    percentile: float  # 0.0 to 100.0%


# ---------------------------------------------------------------------------
# Algorithmic Detection Functions
# ---------------------------------------------------------------------------

def detect_swing_points(
    bars: list[dict[str, Any]],
    left: int = 5,
    right: int = 5,
    kind: str = "SWING",
) -> list[SwingPoint]:
    """
    Detect local swing highs and swing lows using fractal lookback windows.
    kind: 'SWING' (e.g. left=5, right=5) or 'INTERNAL' (e.g. left=3, right=3).
    """
    swings: list[SwingPoint] = []
    n = len(bars)
    if n < left + right + 1:
        return swings

    for i in range(left, n - right):
        hi = bars[i]["h"]
        lo = bars[i]["l"]

        # Check if local high
        is_high = True
        for j in range(i - left, i + right + 1):
            if j != i and bars[j]["h"] >= hi:
                is_high = False
                break

        # Check if local low
        is_low = True
        for j in range(i - left, i + right + 1):
            if j != i and bars[j]["l"] <= lo:
                is_low = False
                break

        if is_high:
            swings.append(
                SwingPoint(
                    index=i,
                    type="HIGH",
                    price=hi,
                    time=bars[i].get("time", ""),
                    date=bars[i].get("date", ""),
                    kind=kind,
                )
            )
        elif is_low:
            swings.append(
                SwingPoint(
                    index=i,
                    type="LOW",
                    price=lo,
                    time=bars[i].get("time", ""),
                    date=bars[i].get("date", ""),
                    kind=kind,
                )
            )

    return swings


def detect_structure_breaks(
    bars: list[dict[str, Any]],
    swings: list[SwingPoint],
    kind: str = "SWING",
) -> tuple[list[StructureBreak], str]:
    """
    Detect Break of Structure (BOS) and Change of Character (CHoCH).
    Returns list of structure breaks and current market trend ('BULLISH' or 'BEARISH').
    """
    breaks: list[StructureBreak] = []
    trend = "NEUTRAL"
    if not swings or len(bars) < 5:
        return breaks, trend

    active_high: SwingPoint | None = None
    active_low: SwingPoint | None = None

    # Track swing history
    for sp in swings:
        if sp.type == "HIGH":
            active_high = sp
        elif sp.type == "LOW":
            active_low = sp

    # Walk through bars chronologically from first swing point
    first_idx = swings[0].index
    last_high: float | None = None
    last_low: float | None = None
    high_broken = False
    low_broken = False

    for i in range(first_idx, len(bars)):
        bar = bars[i]

        # Check for new swing points registered at or before i
        for sp in swings:
            if sp.index == i - 3:  # conservative confirmation delay
                if sp.type == "HIGH":
                    last_high = sp.price
                    high_broken = False
                elif sp.type == "LOW":
                    last_low = sp.price
                    low_broken = False

        c = bar["c"]

        # Check break of last high
        if last_high is not None and not high_broken and c > last_high:
            high_broken = True
            sb_type = "BOS" if trend == "BULLISH" else "CHOCH"
            trend = "BULLISH"
            breaks.append(
                StructureBreak(
                    index=i,
                    type=sb_type,
                    direction="BULLISH",
                    broken_level=last_high,
                    breakout_price=c,
                    time=bar.get("time", ""),
                    date=bar.get("date", ""),
                    kind=kind,
                )
            )

        # Check break of last low
        if last_low is not None and not low_broken and c < last_low:
            low_broken = True
            sb_type = "BOS" if trend == "BEARISH" else "CHOCH"
            trend = "BEARISH"
            breaks.append(
                StructureBreak(
                    index=i,
                    type=sb_type,
                    direction="BEARISH",
                    broken_level=last_low,
                    breakout_price=c,
                    time=bar.get("time", ""),
                    date=bar.get("date", ""),
                    kind=kind,
                )
            )

    return breaks, trend


def detect_order_blocks(
    bars: list[dict[str, Any]],
    structure_breaks: list[StructureBreak],
    kind: str = "SWING",
    max_blocks: int = 3,
    mode: str = "present",
) -> list[OrderBlock]:
    """
    Detect Order Blocks created by impulsive displacement leading to structure breaks.
    - Bullish OB: Last down candle (close < open) prior to the upward expansion.
    - Bearish OB: Last up candle (close > open) prior to the downward expansion.
    Checks mitigation by scanning subsequent price action.
    """
    order_blocks: list[OrderBlock] = []
    n = len(bars)

    for sb in structure_breaks:
        sb_idx = sb.index
        # Look back up to 10 bars before the breakout candle to find the origin candle
        lookback_start = max(0, sb_idx - 12)
        found_ob_idx: int | None = None

        if sb.direction == "BULLISH":
            # Find the lowest/last bearish candle before the impulsive rally
            for k in range(sb_idx - 1, lookback_start - 1, -1):
                if bars[k]["c"] <= bars[k]["o"]:
                    found_ob_idx = k
                    break
            # Fallback to absolute lowest bar in window if all bars were green
            if found_ob_idx is None:
                min_l = min(bars[k]["l"] for k in range(lookback_start, sb_idx))
                for k in range(sb_idx - 1, lookback_start - 1, -1):
                    if bars[k]["l"] == min_l:
                        found_ob_idx = k
                        break

            if found_ob_idx is not None:
                ob_bar = bars[found_ob_idx]
                top = max(ob_bar["h"], max(ob_bar["o"], ob_bar["c"]))
                bottom = ob_bar["l"]
                mid = round((top + bottom) / 2.0, 2)

                ob = OrderBlock(
                    index=found_ob_idx,
                    sb_index=sb_idx,
                    type="BULLISH",
                    kind=kind,
                    top=top,
                    bottom=bottom,
                    mid=mid,
                    open_p=ob_bar["o"],
                    close_p=ob_bar["c"],
                    volume=ob_bar.get("v", 0.0),
                    time=ob_bar.get("time", ""),
                    date=ob_bar.get("date", ""),
                )
                order_blocks.append(ob)

        elif sb.direction == "BEARISH":
            # Find the highest/last bullish candle before the impulsive selloff
            for k in range(sb_idx - 1, lookback_start - 1, -1):
                if bars[k]["c"] >= bars[k]["o"]:
                    found_ob_idx = k
                    break
            if found_ob_idx is None:
                max_h = max(bars[k]["h"] for k in range(lookback_start, sb_idx))
                for k in range(sb_idx - 1, lookback_start - 1, -1):
                    if bars[k]["h"] == max_h:
                        found_ob_idx = k
                        break

            if found_ob_idx is not None:
                ob_bar = bars[found_ob_idx]
                top = ob_bar["h"]
                bottom = min(ob_bar["l"], min(ob_bar["o"], ob_bar["c"]))
                mid = round((top + bottom) / 2.0, 2)

                ob = OrderBlock(
                    index=found_ob_idx,
                    sb_index=sb_idx,
                    type="BEARISH",
                    kind=kind,
                    top=top,
                    bottom=bottom,
                    mid=mid,
                    open_p=ob_bar["o"],
                    close_p=ob_bar["c"],
                    volume=ob_bar.get("v", 0.0),
                    time=ob_bar.get("time", ""),
                    date=ob_bar.get("date", ""),
                )
                order_blocks.append(ob)

    # Check mitigation for all order blocks (scanning bars AFTER breakout candle)
    for ob in order_blocks:
        start_scan = max(ob.sb_index, ob.index) + 1
        for m in range(start_scan, n):
            b = bars[m]
            if ob.type == "BULLISH":
                # If price enters the block from above
                if b["l"] <= ob.top:
                    ob.tested = True
                # If price closes or trades completely below the block bottom, it is fully invalidated/mitigated
                if b["c"] < ob.bottom or b["l"] < (ob.bottom - (ob.bottom * 0.001)):
                    ob.mitigated = True
                    ob.mitigated_by_index = m
                    ob.mitigated_price = b["l"]
                    ob.mitigated_time = f"{b.get('date', '')} {b.get('time', '')}".strip()
                    break
            elif ob.type == "BEARISH":
                # If price enters the block from below
                if b["h"] >= ob.bottom:
                    ob.tested = True
                # If price closes or trades completely above the block top, it is fully invalidated/mitigated
                if b["c"] > ob.top or b["h"] > (ob.top + (ob.top * 0.001)):
                    ob.mitigated = True
                    ob.mitigated_by_index = m
                    ob.mitigated_price = b["h"]
                    ob.mitigated_time = f"{b.get('date', '')} {b.get('time', '')}".strip()
                    break

    # If mode is "present", filter for active (unmitigated) order blocks
    if mode.lower() == "present":
        active_obs = [ob for ob in order_blocks if not ob.mitigated]
        # Return most recent max_blocks
        return active_obs[-max_blocks:] if len(active_obs) > max_blocks else active_obs

    # Historical mode: return most recent max_blocks
    return order_blocks[-max_blocks:] if len(order_blocks) > max_blocks else order_blocks


def detect_fair_value_gaps(
    bars: list[dict[str, Any]],
    mode: str = "present",
    min_size_pct: float = 0.05,
) -> list[FairValueGap]:
    """
    Detect 3-candle Fair Value Gaps (imbalances):
      - Bullish FVG: low[i] > high[i-2]
      - Bearish FVG: high[i] < low[i-2]
    Tracks whether subsequent bars have mitigated or filled the imbalance.
    """
    fvgs: list[FairValueGap] = []
    n = len(bars)
    if n < 3:
        return fvgs

    for i in range(2, n):
        b0 = bars[i - 2]
        b1 = bars[i - 1]
        b2 = bars[i]

        # Bullish FVG
        if b2["l"] > b0["h"]:
            gap_size = round(b2["l"] - b0["h"], 2)
            pct = round((gap_size / b0["h"]) * 100.0, 3)
            if pct >= min_size_pct:
                mid = round((b2["l"] + b0["h"]) / 2.0, 2)
                fvg = FairValueGap(
                    index=i,
                    type="BULLISH",
                    top=b2["l"],
                    bottom=b0["h"],
                    mid=mid,
                    size=gap_size,
                    size_pct=pct,
                    time=b2.get("time", ""),
                    date=b2.get("date", ""),
                )
                fvgs.append(fvg)

        # Bearish FVG
        elif b2["h"] < b0["l"]:
            gap_size = round(b0["l"] - b2["h"], 2)
            pct = round((gap_size / b0["l"]) * 100.0, 3)
            if pct >= min_size_pct:
                mid = round((b0["l"] + b2["h"]) / 2.0, 2)
                fvg = FairValueGap(
                    index=i,
                    type="BEARISH",
                    top=b0["l"],
                    bottom=b2["h"],
                    mid=mid,
                    size=gap_size,
                    size_pct=pct,
                    time=b2.get("time", ""),
                    date=b2.get("date", ""),
                )
                fvgs.append(fvg)

    # Check mitigation by subsequent price action
    for fvg in fvgs:
        for m in range(fvg.index + 1, n):
            b = bars[m]
            if fvg.type == "BULLISH":
                # Price filled down into the gap
                if b["l"] <= fvg.bottom:
                    fvg.mitigated = True
                    fvg.mitigated_by_index = m
                    fvg.mitigated_time = f"{b.get('date', '')} {b.get('time', '')}".strip()
                    break
            elif fvg.type == "BEARISH":
                # Price filled up into the gap
                if b["h"] >= fvg.top:
                    fvg.mitigated = True
                    fvg.mitigated_by_index = m
                    fvg.mitigated_time = f"{b.get('date', '')} {b.get('time', '')}".strip()
                    break

    if mode.lower() == "present":
        # Keep only unmitigated FVGs (most recent 5)
        unmitigated = [g for g in fvgs if not g.mitigated]
        return unmitigated[-5:]

    return fvgs[-10:]


def compute_dealing_range(
    bars: list[dict[str, Any]],
    swings: list[SwingPoint],
) -> DealingRange:
    """
    Compute the active dealing range:
      - Swing High & Swing Low
      - Equilibrium (50%)
      - Premium (>50%) & Discount (<50%) zones
      - OTE (Optimal Trade Entry: 61.8% to 78.6% retracement)
    """
    current_price = bars[-1]["c"] if bars else 100.0

    # Find most recent swing high and swing low
    recent_highs = [s.price for s in swings if s.type == "HIGH"]
    recent_lows = [s.price for s in swings if s.type == "LOW"]

    if recent_highs and recent_lows:
        swing_high = recent_highs[-1]
        swing_low = recent_lows[-1]
    else:
        # Fallback to recent 50 bars high/low
        window = bars[-50:] if len(bars) >= 50 else bars
        swing_high = max(b["h"] for b in window)
        swing_low = min(b["l"] for b in window)

    # Sanity: if current price expands outside, adjust range
    if current_price > swing_high:
        swing_high = current_price
    if current_price < swing_low:
        swing_low = current_price

    range_size = max(0.01, swing_high - swing_low)
    equilibrium = round(swing_low + 0.50 * range_size, 2)

    premium_zone = (equilibrium, round(swing_high, 2))
    discount_zone = (round(swing_low, 2), equilibrium)

    # OTE zone (61.8% to 78.6% retracement from the High)
    ote_low = round(swing_high - 0.786 * range_size, 2)
    ote_high = round(swing_high - 0.618 * range_size, 2)
    ote_zone = (ote_low, ote_high)

    percentile = round(((current_price - swing_low) / range_size) * 100.0, 1)

    if current_price < equilibrium:
        current_zone = "DISCOUNT"
    elif current_price > equilibrium:
        current_zone = "PREMIUM"
    else:
        current_zone = "EQUILIBRIUM"

    return DealingRange(
        swing_high=round(swing_high, 2),
        swing_low=round(swing_low, 2),
        range_size=round(range_size, 2),
        equilibrium=equilibrium,
        premium_zone=premium_zone,
        discount_zone=discount_zone,
        ote_zone=ote_zone,
        current_price=round(current_price, 2),
        current_zone=current_zone,
        percentile=percentile,
    )


# ---------------------------------------------------------------------------
# Strategy Evaluation & Confluence Filter
# ---------------------------------------------------------------------------

def evaluate_luxalgo_smc(
    bars: list[dict[str, Any]],
    symbol: str = "NIFTY",
    mode: str = "present",
    confluence: bool = True,
    max_internal_ob: int = 3,
    max_swing_ob: int = 2,
    tick_size: float = 0.05,
) -> dict[str, Any]:
    """
    Complete LuxAlgo Smart Money Concepts evaluation for a given series of candles.
    """
    if len(bars) < 20:
        raise NSETraderError(f"Insufficient bars ({len(bars)}) for SMC analysis. Need at least 20 bars.")

    # 1. Swing points (Swing: 5/5, Internal: 3/3)
    swing_points = detect_swing_points(bars, left=5, right=5, kind="SWING")
    internal_points = detect_swing_points(bars, left=3, right=3, kind="INTERNAL")

    # 2. Market structure breaks
    swing_breaks, swing_trend = detect_structure_breaks(bars, swing_points, kind="SWING")
    internal_breaks, internal_trend = detect_structure_breaks(bars, internal_points, kind="INTERNAL")

    # 3. Order Blocks (max 2 swing, max 3 internal as specified by user)
    swing_obs = detect_order_blocks(
        bars, swing_breaks, kind="SWING", max_blocks=max_swing_ob, mode=mode
    )
    internal_obs = detect_order_blocks(
        bars, internal_breaks, kind="INTERNAL", max_blocks=max_internal_ob, mode=mode
    )

    # 4. Fair Value Gaps
    fvgs = detect_fair_value_gaps(bars, mode=mode)

    # 5. Premium & Discount Dealing Range
    dealing_range = compute_dealing_range(bars, swing_points if swing_points else internal_points)

    current_price = bars[-1]["c"]
    prev_bar = bars[-2] if len(bars) >= 2 else bars[-1]
    curr_bar = bars[-1]

    # Combine active order blocks
    active_bullish_obs = [ob for ob in swing_obs + internal_obs if ob.type == "BULLISH" and not ob.mitigated]
    active_bearish_obs = [ob for ob in swing_obs + internal_obs if ob.type == "BEARISH" and not ob.mitigated]
    active_bullish_fvgs = [f for f in fvgs if f.type == "BULLISH" and not f.mitigated]
    active_bearish_fvgs = [f for f in fvgs if f.type == "BEARISH" and not f.mitigated]

    # -----------------------------------------------------------------------
    # Confluence Engine & Signal Generation
    # -----------------------------------------------------------------------
    stance = "NEUTRAL"
    reasons: list[str] = []
    confluence_factors: list[dict[str, Any]] = []

    # Proximity helper
    def is_near_zone(p: float, low: float, high: float, tol_pct: float = 0.5) -> bool:
        pad = (high - low) * (tol_pct / 100.0) + (p * 0.003)
        return (low - pad) <= p <= (high + pad)

    # Check Bullish Confluence
    bull_confluences = 0
    bull_factors: list[str] = []

    # Factor 1: Dealing Range in Discount Zone
    in_discount = dealing_range.current_zone == "DISCOUNT"
    in_ote = dealing_range.ote_zone[0] <= current_price <= dealing_range.ote_zone[1]
    if in_discount:
        bull_confluences += 1
        bull_factors.append(f"Price in DISCOUNT zone ({dealing_range.percentile}% of dealing range)")
        if in_ote:
            bull_confluences += 1
            bull_factors.append(f"Optimal Trade Entry (OTE 61.8%-78.6% retracement zone: ₹{dealing_range.ote_zone[0]} - ₹{dealing_range.ote_zone[1]})")

    # Factor 2: Market Structure Trend (Swing or Internal BOS/CHoCH)
    if swing_trend == "BULLISH" or internal_trend == "BULLISH":
        bull_confluences += 1
        bull_factors.append(f"Bullish Structure ({swing_trend} Swing / {internal_trend} Internal)")

    # Factor 3: Bullish Order Block Reaction / Demand Tap
    tested_bull_ob: OrderBlock | None = None
    for ob in active_bullish_obs:
        if is_near_zone(current_price, ob.bottom, ob.top) or (curr_bar["l"] <= ob.top and curr_bar["c"] >= ob.bottom):
            tested_bull_ob = ob
            bull_confluences += 2
            bull_factors.append(f"Reacting from {ob.kind} Bullish Order Block [₹{ob.bottom} - ₹{ob.top}]")
            break

    # Factor 4: Bullish Fair Value Gap Reaction
    tested_bull_fvg: FairValueGap | None = None
    for f in active_bullish_fvgs:
        if is_near_zone(current_price, f.bottom, f.top):
            tested_bull_fvg = f
            bull_confluences += 1
            bull_factors.append(f"Tapping Bullish Fair Value Gap [₹{f.bottom} - ₹{f.top}]")
            break

    # Factor 5: Candle confirmation (rejection / green bar)
    if curr_bar["c"] > curr_bar["o"] or curr_bar["c"] > prev_bar["h"]:
        bull_confluences += 1
        bull_factors.append("Bullish candle rejection / confirmation")

    # Check Bearish Confluence
    bear_confluences = 0
    bear_factors: list[str] = []

    # Factor 1: Dealing Range in Premium Zone
    in_premium = dealing_range.current_zone == "PREMIUM"
    if in_premium:
        bear_confluences += 1
        bear_factors.append(f"Price in PREMIUM zone ({dealing_range.percentile}% of dealing range)")

    # Factor 2: Market Structure Trend
    if swing_trend == "BEARISH" or internal_trend == "BEARISH":
        bear_confluences += 1
        bear_factors.append(f"Bearish Structure ({swing_trend} Swing / {internal_trend} Internal)")

    # Factor 3: Bearish Order Block Reaction / Supply Tap
    tested_bear_ob: OrderBlock | None = None
    for ob in active_bearish_obs:
        if is_near_zone(current_price, ob.bottom, ob.top) or (curr_bar["h"] >= ob.bottom and curr_bar["c"] <= ob.top):
            tested_bear_ob = ob
            bear_confluences += 2
            bear_factors.append(f"Rejecting from {ob.kind} Bearish Order Block [₹{ob.bottom} - ₹{ob.top}]")
            break

    # Factor 4: Bearish Fair Value Gap Reaction
    tested_bear_fvg: FairValueGap | None = None
    for f in active_bearish_fvgs:
        if is_near_zone(current_price, f.bottom, f.top):
            tested_bear_fvg = f
            bear_confluences += 1
            bear_factors.append(f"Rejecting Bearish Fair Value Gap [₹{f.bottom} - ₹{f.top}]")
            break

    # Factor 5: Candle confirmation
    if curr_bar["c"] < curr_bar["o"] or curr_bar["c"] < prev_bar["l"]:
        bear_confluences += 1
        bear_factors.append("Bearish candle rejection / confirmation")

    # Evaluate Stance against Confluence Filter
    trade_plan: dict[str, Any] = {}

    if confluence:
        # STRICT CONFLUENCE FILTER:
        # Long only if IN DISCOUNT and OB/FVG aligned and Bullish Structure
        if in_discount and (tested_bull_ob or tested_bull_fvg or in_ote) and bull_confluences >= 3:
            stance = "BUY"
            reasons = bull_factors

            # Structural Stop Loss
            if tested_bull_ob:
                raw_sl = tested_bull_ob.bottom - (current_price * 0.002)
            elif active_bullish_obs:
                raw_sl = active_bullish_obs[-1].bottom - (current_price * 0.002)
            else:
                raw_sl = dealing_range.swing_low - (current_price * 0.002)
            sl = round_tick(raw_sl, tick_size, "down")

            # Targets: Target 1 = Equilibrium (50%), Target 2 = Range High
            t1 = round_tick(dealing_range.equilibrium, tick_size, "nearest")
            if t1 <= current_price:
                t1 = round_tick(dealing_range.swing_high * 0.98, tick_size, "nearest")
            t2 = round_tick(dealing_range.swing_high, tick_size, "nearest")

            risk = max(0.05, current_price - sl)
            reward1 = max(0.05, t1 - current_price)
            rr = round(reward1 / risk, 2)

            t1_pct = round(((t1 - current_price) / current_price) * 100.0, 2)
            t2_pct = round(((t2 - current_price) / current_price) * 100.0, 2)
            sl_pct = round(((sl - current_price) / current_price) * 100.0, 2)
            trigger_h = curr_bar.get("h", current_price)

            if tested_bull_ob:
                when_to_enter = (
                    f"Pullback to 30m Demand OB [Rs. {tested_bull_ob.bottom:.2f} - Rs. {tested_bull_ob.top:.2f}] "
                    f"or Breakout above trigger 30m high (Rs. {trigger_h:.2f}) between 09:30 - 14:30 IST. "
                    f"Cancel if 30m candle closes below Rs. {sl:.2f}."
                )
            else:
                when_to_enter = (
                    f"Pullback to Discount demand zone (Rs. {sl:.2f} - Rs. {current_price:.2f}) "
                    f"or Breakout above trigger 30m high (Rs. {trigger_h:.2f}) between 09:30 - 14:30 IST. "
                    f"Cancel if 30m candle closes below Rs. {sl:.2f}."
                )

            qty_100k = max(1, int(1000.0 / risk))
            cap_used_100k = round(qty_100k * current_price, 2)
            qty_50k = max(1, int(500.0 / risk))
            cap_used_50k = round(qty_50k * current_price, 2)
            how_much_summary = (
                f"{qty_100k} shares (Rs. {cap_used_100k:,.2f} allocation on Rs. 1L capital; Rs. 1,000 risk cap) "
                f"| Or {qty_50k} shares on Rs. 50k capital"
            )
            for_how_long = "30m Intraday to Swing (2 to 6 hours for Target 1; 1 to 2 trading sessions for Target 2. Auto-square-off at 15:15 IST if day trading)."

            trade_plan = {
                "action": "BUY",
                "setup_name": "LuxAlgo SMC Discount Demand Expansion",
                "entry": round_tick(current_price, tick_size, "nearest"),
                "stop_loss": sl,
                "target_1": t1,
                "target_2": t2,
                "target_1_pct": t1_pct,
                "target_2_pct": t2_pct,
                "sl_pct": sl_pct,
                "rr_ratio": rr,
                "risk_per_share": round(risk, 2),
                "potential_gain_per_share": round(reward1, 2),
                "when_to_enter": when_to_enter,
                "how_much_summary": how_much_summary,
                "qty_100k": qty_100k,
                "capital_allocated_100k": cap_used_100k,
                "qty_50k": qty_50k,
                "capital_allocated_50k": cap_used_50k,
                "holding_duration": for_how_long,
                "invalidation_condition": f"Strict structural invalidation; exit immediately if any 30m candle closes below Rs. {sl:.2f}.",
            }
            if indian_risk_gate and hasattr(indian_risk_gate, "calculate_indian_charges"):
                qty = max(1, int(50000 / current_price))
                charges = indian_risk_gate.calculate_indian_charges(
                    qty=qty, entry_price=current_price, exit_price=t1, side="buy", segment="EQ_INTRADAY"
                )
                gross_gain = round(qty * reward1, 2)
                net_gain = round(gross_gain - charges["total_charges"], 2)
                gross_risk = round(qty * risk, 2)
                total_loss = round(gross_risk + charges["total_charges"], 2)
                net_rr = round(net_gain / total_loss, 2) if total_loss > 0 else rr
                trade_plan.update({
                    "sample_qty_50k": qty,
                    "statutory_taxes_inr": round(charges["total_charges"], 2),
                    "stt_inr": round(charges.get("stt", 0.0), 2),
                    "gst_inr": round(charges.get("gst", 0.0), 2),
                    "net_gain_inr": net_gain,
                    "net_rr_ratio": net_rr,
                })

        elif in_premium and (tested_bear_ob or tested_bear_fvg) and bear_confluences >= 3:
            stance = "SELL"
            reasons = bear_factors

            # Structural Stop Loss
            if tested_bear_ob:
                raw_sl = tested_bear_ob.top + (current_price * 0.002)
            elif active_bearish_obs:
                raw_sl = active_bearish_obs[-1].top + (current_price * 0.002)
            else:
                raw_sl = dealing_range.swing_high + (current_price * 0.002)
            sl = round_tick(raw_sl, tick_size, "up")

            # Targets: Target 1 = Equilibrium (50%), Target 2 = Range Low
            t1 = round_tick(dealing_range.equilibrium, tick_size, "nearest")
            if t1 >= current_price:
                t1 = round_tick(dealing_range.swing_low * 1.02, tick_size, "nearest")
            t2 = round_tick(dealing_range.swing_low, tick_size, "nearest")

            risk = max(0.05, sl - current_price)
            reward1 = max(0.05, current_price - t1)
            rr = round(reward1 / risk, 2)

            t1_pct = round(((current_price - t1) / current_price) * 100.0, 2)
            t2_pct = round(((current_price - t2) / current_price) * 100.0, 2)
            sl_pct = round(((sl - current_price) / current_price) * 100.0, 2)
            trigger_l = curr_bar.get("l", current_price)

            if tested_bear_ob:
                when_to_enter = (
                    f"Rejection from 30m Supply OB [Rs. {tested_bear_ob.bottom:.2f} - Rs. {tested_bear_ob.top:.2f}] "
                    f"or Breakdown below trigger 30m low (Rs. {trigger_l:.2f}) between 09:30 - 14:30 IST. "
                    f"Cancel if 30m candle closes above Rs. {sl:.2f}."
                )
            else:
                when_to_enter = (
                    f"Rejection from Premium supply zone (Rs. {current_price:.2f} - Rs. {sl:.2f}) "
                    f"or Breakdown below trigger 30m low (Rs. {trigger_l:.2f}) between 09:30 - 14:30 IST. "
                    f"Cancel if 30m candle closes above Rs. {sl:.2f}."
                )

            qty_100k = max(1, int(1000.0 / risk))
            cap_used_100k = round(qty_100k * current_price, 2)
            qty_50k = max(1, int(500.0 / risk))
            cap_used_50k = round(qty_50k * current_price, 2)
            how_much_summary = (
                f"{qty_100k} shares (Rs. {cap_used_100k:,.2f} short alloc on Rs. 1L capital; Rs. 1,000 risk cap) "
                f"| Or {qty_50k} shares on Rs. 50k capital"
            )
            for_how_long = "30m Intraday: 2 to 6 hours for Target 1; 1 session for Target 2. Mandatory square-off before 15:15 IST."

            trade_plan = {
                "action": "SELL",
                "setup_name": "LuxAlgo SMC Premium Supply Rejection",
                "entry": round_tick(current_price, tick_size, "nearest"),
                "stop_loss": sl,
                "target_1": t1,
                "target_2": t2,
                "target_1_pct": t1_pct,
                "target_2_pct": t2_pct,
                "sl_pct": sl_pct,
                "rr_ratio": rr,
                "risk_per_share": round(risk, 2),
                "potential_gain_per_share": round(reward1, 2),
                "when_to_enter": when_to_enter,
                "how_much_summary": how_much_summary,
                "qty_100k": qty_100k,
                "capital_allocated_100k": cap_used_100k,
                "qty_50k": qty_50k,
                "capital_allocated_50k": cap_used_50k,
                "holding_duration": for_how_long,
                "invalidation_condition": f"Strict structural invalidation; exit immediately if any 30m candle closes above Rs. {sl:.2f}.",
            }
            if indian_risk_gate and hasattr(indian_risk_gate, "calculate_indian_charges"):
                qty = max(1, int(50000 / current_price))
                charges = indian_risk_gate.calculate_indian_charges(
                    qty=qty, entry_price=current_price, exit_price=t1, side="sell", segment="EQ_INTRADAY"
                )
                gross_gain = round(qty * reward1, 2)
                net_gain = round(gross_gain - charges["total_charges"], 2)
                gross_risk = round(qty * risk, 2)
                total_loss = round(gross_risk + charges["total_charges"], 2)
                net_rr = round(net_gain / total_loss, 2) if total_loss > 0 else rr
                trade_plan.update({
                    "sample_qty_50k": qty,
                    "statutory_taxes_inr": round(charges["total_charges"], 2),
                    "stt_inr": round(charges.get("stt", 0.0), 2),
                    "gst_inr": round(charges.get("gst", 0.0), 2),
                    "net_gain_inr": net_gain,
                    "net_rr_ratio": net_rr,
                })

        else:
            stance = "NEUTRAL"
            if in_premium:
                reasons = [
                    f"DISQUALIFIED BY CONFLUENCE FILTER: Price is in PREMIUM zone ({dealing_range.percentile}%).",
                    f"Smart money does not buy in Premium. Wait for a pullback to Equilibrium (₹{dealing_range.equilibrium}) or Discount Order Block.",
                ]
            elif in_discount:
                reasons = [
                    f"DISQUALIFIED BY CONFLUENCE FILTER: Price is in DISCOUNT zone ({dealing_range.percentile}%).",
                    f"Smart money does not sell in Discount. Wait for a retracement rally to Premium Order Block or Equilibrium (₹{dealing_range.equilibrium}).",
                ]
            else:
                reasons = [
                    "Confluence not met: Price is consolidating near equilibrium without an active Order Block or FVG test.",
                    f"Current dealing range: Low ₹{dealing_range.swing_low} | EQ ₹{dealing_range.equilibrium} | High ₹{dealing_range.swing_high}",
                ]
    else:
        # Non-strict mode
        if bull_confluences > bear_confluences and bull_confluences >= 2:
            stance = "BUY"
            reasons = bull_factors
        elif bear_confluences > bull_confluences and bear_confluences >= 2:
            stance = "SELL"
            reasons = bear_factors
        else:
            stance = "NEUTRAL"
            reasons = ["Lack of directional structure"]

    return {
        "symbol": symbol,
        "mode": mode,
        "confluence_filter": confluence,
        "current_price": current_price,
        "dealing_range": asdict(dealing_range),
        "swing_structure": {
            "trend": swing_trend,
            "breaks": [asdict(b) for b in swing_breaks[-5:]],
            "order_blocks": [asdict(ob) for ob in swing_obs],
        },
        "internal_structure": {
            "trend": internal_trend,
            "breaks": [asdict(b) for b in internal_breaks[-5:]],
            "order_blocks": [asdict(ob) for ob in internal_obs],
        },
        "fair_value_gaps": [asdict(f) for f in fvgs],
        "stance": stance,
        "confluence_reasons": reasons,
        "bull_score": bull_confluences,
        "bear_score": bear_confluences,
        "trade_plan": trade_plan,
    }


# ---------------------------------------------------------------------------
# Terminal UI Formatting
# ---------------------------------------------------------------------------

def format_smc_report(eval_res: dict[str, Any], color: bool | None = None) -> str:
    """Format comprehensive LuxAlgo SMC report with terminal visuals and tables."""
    ui = UI(color=color)
    lines: list[str] = []

    sym = eval_res["symbol"]
    cp = eval_res["current_price"]
    dr = eval_res["dealing_range"]
    stance = eval_res["stance"]
    swing_s = eval_res["swing_structure"]
    int_s = eval_res["internal_structure"]

    # Header Box
    lines.append("")
    lines.append(ui.bold(ui.yellow("=" * 86)))
    lines.append(
        ui.bold(ui.yellow(f"   LUXALGO SMART MONEY CONCEPTS (SMC) -- {sym} (LTP: {format_inr(cp)})"))
    )
    lines.append(ui.bold(ui.yellow("=" * 86)))

    # Configuration summary
    mode_str = ui.cyan(f"MODE: {eval_res['mode'].upper()}")
    conf_str = ui.green("CONFLUENCE FILTER: ACTIVE") if eval_res["confluence_filter"] else ui.dim("CONFLUENCE: OFF")
    lines.append(f"  Configuration: {mode_str} | {conf_str} | Internal OBs: 3 | Swing OBs: 2")
    lines.append("")

    # Dealing Range & Premium/Discount Matrix
    zone = dr["current_zone"]
    pct = dr["percentile"]
    zone_color = ui.green if zone == "DISCOUNT" else (ui.red if zone == "PREMIUM" else ui.yellow)

    lines.append(ui.bold(ui.cyan("── PREMIUM / DISCOUNT DEALING RANGE (50% EQUILIBRIUM) ─────────────────")))
    lines.append(f"  Range High (Swing High) : {ui.bold(format_inr(dr['swing_high']))} [100.0%]")
    lines.append(f"  Premium Supply Zone     : ₹{dr['premium_zone'][0]} to ₹{dr['premium_zone'][1]} (>50% range)")
    lines.append(f"  Equilibrium Line (50%)  : {ui.bold(ui.yellow(format_inr(dr['equilibrium'])))}")
    lines.append(f"  Discount Demand Zone    : ₹{dr['discount_zone'][0]} to ₹{dr['discount_zone'][1]} (<50% range)")
    lines.append(f"  Optimal Trade Entry(OTE): ₹{dr['ote_zone'][0]} to ₹{dr['ote_zone'][1]} (61.8% - 78.6% Retracement)")
    lines.append(f"  Range Low (Swing Low)   : {ui.bold(format_inr(dr['swing_low']))} [0.0%]")
    lines.append(
        f"  Current Price Position  : {zone_color(ui.bold(format_inr(cp)))} -> {zone_color(ui.bold(zone))} ({pct}% of range)"
    )
    lines.append("")

    # Market Structure (Swing & Internal)
    lines.append(ui.bold(ui.cyan("── MARKET STRUCTURE & RECENT BREAKS (BOS / CHoCH) ─────────────────────")))
    st_color = ui.green if swing_s["trend"] == "BULLISH" else ui.red
    it_color = ui.green if int_s["trend"] == "BULLISH" else ui.red
    lines.append(f"  Macro Swing Trend    : {st_color(ui.bold(swing_s['trend']))}")
    lines.append(f"  Internal Micro Trend : {it_color(ui.bold(int_s['trend']))}")

    sb_rows = []
    for sb in (swing_s["breaks"] + int_s["breaks"])[-4:]:
        sb_rows.append([
            sb.get("time") or sb.get("date", "-"),
            sb["kind"],
            sb["type"],
            sb["direction"],
            format_inr(sb["broken_level"]),
            format_inr(sb["breakout_price"]),
        ])
    if sb_rows:
        lines.append(
            ui.table(
                headers=["Time", "Scale", "Break Type", "Direction", "Broken Level", "Breakout Price"],
                rows=sb_rows,
                alignments=["left", "center", "center", "center", "right", "right"],
            )
        )
    else:
        lines.append("  No recent structure breaks confirmed.")
    lines.append("")

    # Order Blocks Table
    lines.append(ui.bold(ui.cyan("── ACTIVE UNMITIGATED ORDER BLOCKS (INTERNAL: 3, SWING: 2) ────────────")))
    all_obs = swing_s["order_blocks"] + int_s["order_blocks"]
    if all_obs:
        ob_rows = []
        for ob in all_obs:
            t_col = ui.green(ob["type"]) if ob["type"] == "BULLISH" else ui.red(ob["type"])
            mit_str = ui.dim("Mitigated") if ob.get("mitigated") else ui.bold(ui.green("ACTIVE UNMITIGATED"))
            ob_rows.append([
                ob.get("time") or ob.get("date", "-"),
                ob["kind"],
                t_col,
                format_inr(ob["bottom"]),
                format_inr(ob["mid"]),
                format_inr(ob["top"]),
                mit_str,
            ])
        lines.append(
            ui.table(
                headers=["Created", "Scale", "OB Type", "Bottom (Demand)", "50% Mid", "Top (Supply)", "Status"],
                rows=ob_rows,
                alignments=["left", "center", "center", "right", "right", "right", "center"],
            )
        )
    else:
        lines.append("  No active unmitigated order blocks in current lookback window.")
    lines.append("")

    # Fair Value Gaps Table
    lines.append(ui.bold(ui.cyan("── FAIR VALUE GAPS (FVG / IMBALANCES) ─────────────────────────────────")))
    fvgs = eval_res.get("fair_value_gaps", [])
    if fvgs:
        fvg_rows = []
        for f in fvgs:
            t_col = ui.green(f["type"]) if f["type"] == "BULLISH" else ui.red(f["type"])
            mit_str = ui.dim("Filled") if f.get("mitigated") else ui.bold(ui.green("OPEN UNFILLED"))
            fvg_rows.append([
                f.get("time") or f.get("date", "-"),
                t_col,
                format_inr(f["bottom"]),
                format_inr(f["mid"]),
                format_inr(f["top"]),
                f"{f['size_pct']}%",
                mit_str,
            ])
        lines.append(
            ui.table(
                headers=["Time", "Gap Type", "Lower Bound", "Mid (CE 50%)", "Upper Bound", "Size %", "Status"],
                rows=fvg_rows,
                alignments=["left", "center", "right", "right", "right", "right", "center"],
            )
        )
    else:
        lines.append("  No active open Fair Value Gaps.")
    lines.append("")

    # Trade Stance & Action Brief
    lines.append(ui.bold(ui.yellow("── LUXALGO CONFLUENCE VERDICT & TRADE PLAN ────────────────────────────")))
    st_badge = (
        ui.bold(ui.green("▶ BUY / LONG SETUP"))
        if stance == "BUY"
        else (ui.bold(ui.red("▶ SELL / SHORT SETUP")) if stance == "SELL" else ui.bold(ui.yellow("⏸ NEUTRAL / WAIT")))
    )
    lines.append(f"  Strategy Stance : {st_badge}")
    lines.append("  Confluence Notes:")
    for r in eval_res["confluence_reasons"]:
        lines.append(f"    • {r}")

    tp = eval_res.get("trade_plan", {})
    if tp and stance in ("BUY", "SELL"):
        lines.append("")
        lines.append(ui.bold(ui.cyan("  Trade Execution Parameters:")))
        lines.append(f"    Action           : {ui.bold(tp['action'])}")
        lines.append(f"    Setup            : {tp['setup_name']}")
        lines.append(f"    When to Enter    : {ui.bold(tp.get('when_to_enter', ''))}")
        lines.append(f"    Entry Level      : {ui.bold(format_inr(tp['entry']))}")
        t1_pct_str = f"+{tp.get('target_1_pct', 0.0)}%" if tp['action'] == "BUY" else f"-{tp.get('target_1_pct', 0.0)}%"
        t2_pct_str = f"+{tp.get('target_2_pct', 0.0)}%" if tp['action'] == "BUY" else f"-{tp.get('target_2_pct', 0.0)}%"
        lines.append(f"    Target 1 (50%)   : {ui.bold(ui.green(format_inr(tp['target_1'])))} ({ui.bold(ui.green(t1_pct_str))}) (Equilibrium TP)")
        lines.append(f"    Target 2 (100%)  : {ui.bold(ui.green(format_inr(tp['target_2'])))} ({ui.bold(ui.green(t2_pct_str))}) (Opposing Liquidity Pool)")
        sl_pct_str = f"{tp.get('sl_pct', 0.0):+.2f}%"
        lines.append(f"    Stop Loss (SL)   : {ui.bold(ui.red(format_inr(tp['stop_loss'])))} ({ui.bold(ui.red(sl_pct_str))})")
        lines.append(f"    How Much to Buy  : {ui.bold(ui.cyan(tp.get('how_much_summary', '')))}")
        lines.append(f"    For How Long     : {ui.bold(ui.yellow(tp.get('holding_duration', '')))}")
        rr_val = tp.get('rr_ratio', 1.0)
        lines.append(f"    Gross R:R Ratio  : {ui.bold(ui.yellow(f'{rr_val}:1'))}")
        if "net_rr_ratio" in tp:
            net_rr_val = tp['net_rr_ratio']
            lines.append(f"    2026 Net R:R     : {ui.bold(ui.green(f'{net_rr_val}:1'))} (After 2026 STT, GST 18%, Stamp Duty & SEBI fees)")
            lines.append(f"    Sizing (Rs.50k)  : {tp.get('sample_qty_50k')} shares | Roundtrip Taxes: {format_inr(tp.get('statutory_taxes_inr', 0.0))} | Net Gain: {ui.green(format_inr(tp.get('net_gain_inr', 0.0)))}")
        lines.append(f"    Invalidation     : {tp.get('invalidation_condition', '')}")

    lines.append("")
    lines.append(ui.dim("  Statutory Disclaimer: Educational LuxAlgo SMC strategy model. Strictly paper-only."))
    lines.append(ui.bold(ui.yellow("=" * 86)))
    lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Symbol Fetching & Execution Runner
# ---------------------------------------------------------------------------

def aggregate_5m_to_30m(bars_5m: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate 5-minute candles into 30-minute standard SMC bars."""
    from nse_data_loader import NSE_OPEN_MIN
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for b in bars_5m:
        slot = b.get("slot")
        if slot is None:
            t_str = b.get("time", "09:15")
            parts = t_str.split(":")
            mins = int(parts[0]) * 60 + int(parts[1])
            slot = max(0, (mins - NSE_OPEN_MIN) // 5)
        bucket = slot // 6
        grouped.setdefault((b["date"], bucket), []).append(b)
    out: list[dict[str, Any]] = []
    for (day, bucket) in sorted(grouped):
        chunk = grouped[(day, bucket)]
        mins = NSE_OPEN_MIN + bucket * 30
        out.append(
            {
                "date": day,
                "time": f"{mins // 60:02d}:{mins % 60:02d}",
                "o": chunk[0]["o"],
                "h": max(x["h"] for x in chunk),
                "l": min(x["l"] for x in chunk),
                "c": chunk[-1]["c"],
                "v": sum(x.get("v", 0) for x in chunk),
                "complete": len(chunk) == 6,
            }
        )
    return out


def run_smc_analysis(
    symbol: str,
    timeframe: str = "30m",
    mode: str = "present",
    confluence: bool = True,
    offline_chart: str | None = None,
) -> dict[str, Any]:
    """Run end-to-end SMC analysis for a symbol."""
    sym_info = normalize_symbol(symbol)
    yahoo_sym = sym_info["yahoo"]
    base_sym = sym_info["base"]

    if offline_chart:
        raw_text = read_offline_chart(offline_chart, yahoo_sym)
        chart_res = extract_chart_result(raw_text, yahoo_sym)
        _, bars = parse_bars_from_chart(chart_res, timeframe)
    else:
        tf = timeframe.lower()
        if tf in ("30m", "30min"):
            # Fetch 60d 5m and aggregate to 30m for standard SMC structure
            raw_text = fetch_yahoo_chart(yahoo_sym, range_="60d", interval="5m")
            chart_res = extract_chart_result(raw_text, yahoo_sym)
            _, bars_5m = parse_bars_from_chart(chart_res, "5m")
            bars = aggregate_5m_to_30m(bars_5m)
        elif tf in ("15m", "15min"):
            raw_text = fetch_yahoo_chart(yahoo_sym, range_="60d", interval="5m")
            chart_res = extract_chart_result(raw_text, yahoo_sym)
            _, bars_5m = parse_bars_from_chart(chart_res, "5m")
            bars = aggregate_5m_to_15m(bars_5m)
        elif tf in ("5m", "5min"):
            raw_text = fetch_yahoo_chart(yahoo_sym, range_="30d", interval="5m")
            chart_res = extract_chart_result(raw_text, yahoo_sym)
            _, bars = parse_bars_from_chart(chart_res, "5m")
        elif tf in ("1d", "daily"):
            raw_text = fetch_yahoo_chart(yahoo_sym, range_="1y", interval="1d")
            chart_res = extract_chart_result(raw_text, yahoo_sym)
            _, bars = parse_bars_from_chart(chart_res, "1d")
        else:
            raw_text = fetch_yahoo_chart(yahoo_sym, range_="60d", interval="5m")
            chart_res = extract_chart_result(raw_text, yahoo_sym)
            _, bars_5m = parse_bars_from_chart(chart_res, "5m")
            bars = aggregate_5m_to_30m(bars_5m)

    return evaluate_luxalgo_smc(
        bars=bars,
        symbol=base_sym,
        mode=mode,
        confluence=confluence,
        max_internal_ob=3,
        max_swing_ob=2,
    )


def scan_smc_watchlist(
    symbols: list[str],
    timeframe: str = "30m",
    mode: str = "present",
    confluence: bool = True,
    filter_stance: str | None = None,
) -> list[dict[str, Any]]:
    """Scan a universe of symbols and return ranked opportunities."""
    results: list[dict[str, Any]] = []
    ui = UI(color=None)

    safe_print(
        ui.bold(
            ui.yellow(
                f"\nScanning {len(symbols)} symbols with LuxAlgo Smart Money Concepts ({timeframe}, Mode: {mode.upper()})...\n"
            )
        )
    )

    for i, s in enumerate(symbols, 1):
        try:
            res = run_smc_analysis(s, timeframe=timeframe, mode=mode, confluence=confluence)
            st = res["stance"]
            if filter_stance and filter_stance.upper() != "ALL" and st != filter_stance.upper():
                continue
            results.append(res)
            st_color = ui.green if st == "BUY" else (ui.red if st == "SELL" else ui.dim)
            safe_print(f"  [{i}/{len(symbols)}] {s:<12} -> {st_color(st):<12} ({res['dealing_range']['current_zone']})")
        except Exception as exc:
            safe_print(ui.dim(f"  [{i}/{len(symbols)}] {s:<12} -> SKIPPED ({exc})"))

    # Render Opportunities Master Table & Cards
    active_opps = [r for r in results if r.get("trade_plan") and r["stance"] in ("BUY", "SELL")]
    if active_opps:
        safe_print("")
        safe_print(ui.bold(ui.yellow("=" * 116)))
        safe_print(ui.bold(ui.yellow("   LUXALGO SMC OPPORTUNITIES MASTER TABLE (ENTRY, SL, TARGET %, SIZING & DURATION)")))
        safe_print(ui.bold(ui.yellow("=" * 116)))
        table_rows = []
        for r in active_opps:
            tp = r["trade_plan"]
            sym = r["symbol"]
            act = ui.bold(ui.green(tp["action"])) if tp["action"] == "BUY" else ui.bold(ui.red(tp["action"]))
            entry_str = format_inr(tp["entry"])
            sl_str = f"{format_inr(tp['stop_loss'])} ({tp.get('sl_pct', 0.0):+.1f}%)"
            t1_str = f"{format_inr(tp['target_1'])} (+{tp.get('target_1_pct', 0.0):.1f}%)"
            t2_str = f"{format_inr(tp['target_2'])} (+{tp.get('target_2_pct', 0.0):.1f}%)"
            how_much = f"{tp.get('qty_100k', tp.get('sample_qty_50k', 1))} shs"
            duration = "2-6 Hrs (30m)"
            net_rr = f"{tp.get('net_rr_ratio', tp.get('rr_ratio', 1.0))}:1"
            table_rows.append([sym, act, entry_str, sl_str, t1_str, t2_str, how_much, net_rr, duration])

        headers = ["Symbol", "Action", "When (Entry)", "Stop Loss (% Risk)", "Target 1 (% Gain)", "Target 2 (% Gain)", "How Much (1L)", "Net R:R", "Holding Duration"]
        safe_print(ui.table(headers, table_rows, alignments=["left", "center", "right", "right", "right", "right", "center", "center", "left"]))
        safe_print("")

        safe_print(ui.bold(ui.cyan("── ACTIONABLE OPPORTUNITY DETAIL CARDS ───────────────────────────────────────────────")))
        for r in active_opps:
            tp = r["trade_plan"]
            act_badge = ui.bold(ui.green(f"[{tp['action']} SETUP]")) if tp["action"] == "BUY" else ui.bold(ui.red(f"[{tp['action']} SETUP]"))
            t1_pct_val = tp.get("target_1_pct", 0.0)
            t2_pct_val = tp.get("target_2_pct", 0.0)
            sl_pct_val = tp.get("sl_pct", 0.0)
            net_rr_val = tp.get("net_rr_ratio", tp.get("rr_ratio", 1.0))
            tax_val = tp.get("statutory_taxes_inr", 0.0)

            safe_print(f"\n▶ {act_badge} {ui.bold(r['symbol'])} -- LTP: {format_inr(r['current_price'])}")
            safe_print(f"  • When to Buy/Sell : {tp.get('when_to_enter')}")
            safe_print(f"  • Target 1 (% Gain): {ui.bold(ui.green(format_inr(tp['target_1'])))} ({ui.bold(ui.green(f'+{t1_pct_val}%'))}) | Target 2: {ui.bold(ui.green(format_inr(tp['target_2'])))} ({ui.bold(ui.green(f'+{t2_pct_val}%'))})")
            safe_print(f"  • Stop Loss (% SL) : {ui.bold(ui.red(format_inr(tp['stop_loss'])))} ({ui.bold(ui.red(f'{sl_pct_val:+.2f}%'))}) -> {tp.get('invalidation_condition')}")
            safe_print(f"  • How Much to Buy  : {ui.cyan(tp.get('how_much_summary'))}")
            safe_print(f"  • For How Long     : {ui.yellow(tp.get('holding_duration'))}")
            safe_print(f"  • 2026 Net R:R     : {ui.green(f'{net_rr_val}:1')} (Post-tax roundtrip: {format_inr(tax_val)})")
    else:
        safe_print(ui.yellow("\nNo active confluence-confirmed BUY or SELL opportunities found in this scan batch."))
        safe_print(ui.dim("All symbols currently in consolidation, awaiting pullback to discount, or disqualified by confluence filter."))

    return results


# ---------------------------------------------------------------------------
# CLI Parser & Main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="LuxAlgo Smart Money Concepts (SMC) Strategy & Scanner for NSE/BSE",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "symbol",
        nargs="?",
        default=None,
        help="NSE/BSE symbol (e.g. RELIANCE, SBIN, NIFTY) to evaluate",
    )
    p.add_argument(
        "--timeframe",
        default="30m",
        choices=["5m", "15m", "30m", "1h", "1d"],
        help="Candle timeframe for SMC structure (default: 30m)",
    )
    p.add_argument(
        "--mode",
        default="present",
        choices=["present", "historical"],
        help="SMC mode: 'present' focuses on active unmitigated OBs & range; 'historical' shows past resolved",
    )
    p.add_argument(
        "--confluence",
        action="store_true",
        default=True,
        help="Activate Confluence Filter (enforce discount buy, premium sell, OB/FVG test)",
    )
    p.add_argument(
        "--no-confluence",
        action="store_false",
        dest="confluence",
        help="Disable Confluence Filter",
    )
    p.add_argument(
        "--internal-ob",
        type=int,
        default=3,
        help="Max internal order blocks to track",
    )
    p.add_argument(
        "--swing-ob",
        type=int,
        default=2,
        help="Max swing order blocks to track",
    )
    p.add_argument(
        "--pool",
        default=None,
        choices=["nifty50", "niftybank", "fno"],
        help="Scan pool of symbols using SMC strategy",
    )
    p.add_argument(
        "--filter",
        default=None,
        choices=["BUY", "SELL", "ALL"],
        help="Filter scanner output by stance",
    )
    p.add_argument(
        "--offline-chart",
        default=None,
        help="Path to offline chart JSON file for testing",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Output raw JSON analysis",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.pool:
        import scan_watchlist
        symbols = scan_watchlist.load_symbols_from_source(pool=args.pool)
        results = scan_smc_watchlist(
            symbols=symbols,
            timeframe=args.timeframe,
            mode=args.mode,
            confluence=args.confluence,
            filter_stance=args.filter,
        )
        if args.json:
            safe_print(json.dumps(results, indent=2))
        return 0

    sym = args.symbol or "RELIANCE"
    try:
        res = run_smc_analysis(
            symbol=sym,
            timeframe=args.timeframe,
            mode=args.mode,
            confluence=args.confluence,
            offline_chart=args.offline_chart,
        )
        if args.json:
            safe_print(json.dumps(res, indent=2))
        else:
            safe_print(format_smc_report(res))
        return 0
    except Exception as exc:
        ui = UI(color=None)
        safe_print(ui.red(f"Error executing SMC analysis on {sym}: {exc}"))
        return 1


if __name__ == "__main__":
    sys.exit(main())
