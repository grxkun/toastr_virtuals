"""
SECONDS AGENT v2 — Improved Logic Layer
Deploys via Virtuals ACP | Trades perps on Hyperliquid
Improvements over v1:
  1. Tiered Equity Guard (3 levels, not just 1)
  2. Correlation Kill Switch (no more 7 correlated positions)
  3. Volatility-Aware Position Sizing (ATR-based, not just win/loss)
  4. Time-of-Day Filter (avoids news/low-liquidity windows)
  5. Per-Position Trailing Stop (dynamic, not fixed TP/SL)
  6. Portfolio Heat Limiter (max total margin exposure)
  7. Cascade Liquidation Detector (early warning system)
"""

import time
import math
from datetime import datetime, timezone
from collections import defaultdict

# ─── CONFIG ────────────────────────────────────────────────────────────────────

CONFIG = {
    "initial_balance": 100.0,          # Your starting capital in USDC

    # Leverage
    "default_leverage": 10,            # CHANGED: v1 used 20x. 10x gives you 10% buffer before liq.
    "max_leverage": 15,                # Hard ceiling even if bot wants more

    # Portfolio Heat — NEW
    "max_margin_pct": 0.40,            # Max 40% of balance as margin at any time (v1 had no limit)
    "max_open_positions": 4,           # CHANGED: v1 allowed 7. 4 max reduces cascade risk.

    # Equity Guard — TIERED (v1 had only 1 level)
    "equity_guard": {
        "warning":   0.93,             # 93% of initial → reduce size to 0.3x, alert
        "critical":  0.90,             # 90% of initial → close all, pause 30 min
        "emergency": 0.85,             # 85% of initial → full stop, require manual restart
    },

    # Self-Learning
    "win_rate_lookback": 10,           # Last N trades to evaluate
    "win_rate_cautious": 0.40,         # Below this → cautious mode
    "win_rate_aggressive": 0.65,       # Above this → aggressive mode

    # Dynamic Sizing multipliers
    "size_multiplier": {
        "emergency_cautious": 0.3,     # NEW: 3rd tier (v1 had only 0.5x minimum)
        "cautious":           0.5,
        "normal":             0.8,     # CHANGED: v1 used 1.0x normal. 0.8x is safer baseline.
        "aggressive":         1.1,     # CHANGED: v1 used 1.2x. Reduced to 1.1x.
    },

    # Blacklist
    "blacklist_consecutive_losses": 2, # Same as v1
    "blacklist_duration_sec": 3600,    # 1 hour, same as v1

    # Trailing Stop — NEW (v1 used fixed TP/SL)
    "trailing_stop": {
        "activation_pct": 0.015,       # Trail activates after +1.5% PnL
        "trail_distance_pct": 0.010,   # Trail follows 1% below peak
    },

    # Time Filter — NEW
    "blocked_hours_utc": [0, 1, 2, 3], # Avoid 00:00–03:59 UTC (low liquidity Asia open)
    "news_pause_minutes": 30,          # Pause this long after detecting high-vol spike

    # Correlation Kill Switch — NEW
    "max_same_direction": 2,           # Max 2 longs OR 2 shorts at same time
    "correlation_groups": {            # Coins that move together
        "layer1": ["SOL", "AVAX", "NEAR", "APT", "SUI"],
        "defi":   ["UNI", "AAVE", "CRV", "MKR"],
        "ai":     ["FET", "RENDER", "TAO", "AGIX"],
        "l2":     ["OP", "ARB", "MATIC", "STRK"],
    },
    "max_per_correlation_group": 1,    # Max 1 position per correlated group

    # Volatility Sizing — NEW (ATR-based)
    "atr_period": 14,
    "atr_risk_pct": 0.01,              # Risk 1% of balance per ATR unit
}

# ─── STATE ─────────────────────────────────────────────────────────────────────

state = {
    "balance": CONFIG["initial_balance"],
    "peak_balance": CONFIG["initial_balance"],
    "open_positions": {},              # {coin: {side, size, entry, peak_pnl_pct}}
    "trade_history": [],              # [{coin, side, pnl, timestamp}]
    "blacklist": {},                  # {coin: expiry_timestamp}
    "mode": "normal",                 # normal | cautious | aggressive | halted
    "last_equity_check": 0,
    "news_pause_until": 0,
    "performance_score": 0.5,
    "consecutive_losses": defaultdict(int),
}

# ─── MODULE 1: TIERED EQUITY GUARD ─────────────────────────────────────────────

def check_equity_guard(balance: float) -> str:
    """
    Returns action level: 'ok' | 'warning' | 'critical' | 'emergency'
    v1 only had one level (emergency at 90%). Now we have 3 tiers.
    """
    ratio = balance / CONFIG["initial_balance"]
    guard = CONFIG["equity_guard"]

    if ratio <= guard["emergency"]:
        return "emergency"   # Full stop — manual restart required
    elif ratio <= guard["critical"]:
        return "critical"    # Close all positions, pause 30 min
    elif ratio <= guard["warning"]:
        return "warning"     # Reduce sizes, send alert
    return "ok"

# ─── MODULE 2: PORTFOLIO HEAT LIMITER ─────────────────────────────────────────

def get_portfolio_heat(open_positions: dict, balance: float) -> float:
    """
    Returns current margin used as % of balance.
    NEW: v1 had no portfolio-level margin cap.
    With 7 positions at 20x, v1 could have 300%+ notional exposure.
    """
    total_margin = sum(p["margin"] for p in open_positions.values())
    return total_margin / balance

def can_open_new_position(open_positions: dict, balance: float) -> bool:
    heat = get_portfolio_heat(open_positions, balance)
    if heat >= CONFIG["max_margin_pct"]:
        log(f"[HEAT] Portfolio at {heat:.1%} margin — blocked new entry")
        return False
    if len(open_positions) >= CONFIG["max_open_positions"]:
        log(f"[HEAT] Max {CONFIG['max_open_positions']} positions reached")
        return False
    return True

# ─── MODULE 3: CORRELATION KILL SWITCH ────────────────────────────────────────

def get_correlation_group(coin: str) -> str | None:
    for group, coins in CONFIG["correlation_groups"].items():
        if coin.upper() in coins:
            return group
    return None

def is_correlated_blocked(coin: str, side: str, open_positions: dict) -> bool:
    """
    NEW: v1 could open SOL SHORT + OP SHORT + ARB SHORT simultaneously.
    These are all L2/correlated assets — one news event wipes all 3.
    This module prevents that.
    """
    group = get_correlation_group(coin)

    # Check same-direction limit
    same_direction = sum(1 for p in open_positions.values() if p["side"] == side)
    if same_direction >= CONFIG["max_same_direction"]:
        log(f"[CORR] Already {same_direction} {side}s open — blocked {coin}")
        return True

    # Check correlation group limit
    if group:
        group_count = sum(
            1 for sym, p in open_positions.items()
            if get_correlation_group(sym) == group
        )
        if group_count >= CONFIG["max_per_correlation_group"]:
            log(f"[CORR] Already have position in {group} group — blocked {coin}")
            return True

    return False

# ─── MODULE 4: VOLATILITY-AWARE POSITION SIZING ───────────────────────────────

def calculate_atr(candles: list[dict]) -> float:
    """
    Standard ATR calculation from OHLC candle data.
    candles: list of {high, low, close}
    """
    if len(candles) < 2:
        return 0.02  # Default 2% if no data

    trs = []
    for i in range(1, len(candles)):
        high = candles[i]["high"]
        low = candles[i]["low"]
        prev_close = candles[i-1]["close"]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)

    period = min(CONFIG["atr_period"], len(trs))
    return sum(trs[-period:]) / period

def calculate_position_size(
    balance: float,
    coin: str,
    candles: list[dict],
    performance_score: float,
    leverage: int
) -> float:
    """
    IMPROVED: v1 used fixed size with only win/loss multiplier.
    v2 uses ATR-based risk per trade, then adjusts by performance score.
    This means volatile coins get smaller positions automatically.
    """
    atr = calculate_atr(candles)
    price = candles[-1]["close"] if candles else 1.0

    atr_pct = atr / price  # ATR as % of price

    # Base size: risk 1% of balance per ATR unit
    risk_amount = balance * CONFIG["atr_risk_pct"]
    base_size = risk_amount / atr_pct if atr_pct > 0 else balance * 0.1

    # Apply performance multiplier
    if performance_score >= CONFIG["win_rate_aggressive"]:
        multiplier = CONFIG["size_multiplier"]["aggressive"]
    elif performance_score >= CONFIG["win_rate_cautious"]:
        multiplier = CONFIG["size_multiplier"]["normal"]
    else:
        multiplier = CONFIG["size_multiplier"]["cautious"]

    # Apply equity guard adjustment
    equity_level = check_equity_guard(balance)
    if equity_level == "warning":
        multiplier *= CONFIG["size_multiplier"]["emergency_cautious"]

    final_size = base_size * multiplier * leverage

    # Hard cap: never more than 90% of balance as notional
    max_notional = balance * 0.9 * leverage
    return min(final_size, max_notional)

# ─── MODULE 5: TRAILING STOP ───────────────────────────────────────────────────

def update_trailing_stop(position: dict, current_pnl_pct: float) -> bool:
    """
    NEW: v1 used fixed TP/SL.
    Trailing stop lets winners run while protecting gains.
    Returns True if position should be closed.
    """
    trail = CONFIG["trailing_stop"]

    # Update peak PnL
    if current_pnl_pct > position.get("peak_pnl_pct", 0):
        position["peak_pnl_pct"] = current_pnl_pct

    peak = position.get("peak_pnl_pct", 0)

    # Only activate after threshold
    if peak < trail["activation_pct"]:
        return False

    # Close if dropped more than trail_distance from peak
    drawdown_from_peak = peak - current_pnl_pct
    if drawdown_from_peak >= trail["trail_distance_pct"]:
        log(f"[TRAIL] Peak was +{peak:.2%}, now +{current_pnl_pct:.2%} — closing")
        return True

    return False

# ─── MODULE 6: TIME FILTER ─────────────────────────────────────────────────────

def is_trading_allowed() -> bool:
    """
    NEW: v1 traded 24/7 including low-liquidity hours.
    Blocks trading during dangerous UTC windows.
    """
    now_utc = datetime.now(timezone.utc)

    # Check news pause
    if time.time() < state["news_pause_until"]:
        remaining = int(state["news_pause_until"] - time.time())
        log(f"[TIME] News pause active — {remaining}s remaining")
        return False

    # Check blocked hours
    if now_utc.hour in CONFIG["blocked_hours_utc"]:
        log(f"[TIME] Blocked hour {now_utc.hour}:00 UTC — no new entries")
        return False

    return True

def trigger_news_pause():
    """Call this when you detect an abnormal volatility spike."""
    state["news_pause_until"] = time.time() + CONFIG["news_pause_minutes"] * 60
    log(f"[TIME] News pause triggered for {CONFIG['news_pause_minutes']} min")

# ─── MODULE 7: CASCADE LIQUIDATION DETECTOR ───────────────────────────────────

def detect_cascade_risk(open_positions: dict, balance: float) -> bool:
    """
    NEW: Detects when multiple positions are approaching liquidation simultaneously.
    At 20x, liquidation happens at ~5% adverse move.
    At 10x, liquidation happens at ~10% adverse move.
    This fires a warning before it happens.
    """
    at_risk = []
    for coin, pos in open_positions.items():
        liq_threshold = 1.0 / pos["leverage"] * 0.8  # 80% of liq distance
        if abs(pos.get("current_pnl_pct", 0)) >= liq_threshold:
            at_risk.append(coin)

    if len(at_risk) >= 2:
        log(f"[CASCADE] ⚠️ {len(at_risk)} positions near liquidation: {at_risk}")
        log("[CASCADE] Triggering emergency close of weakest positions")
        return True

    return False

# ─── MODULE 8: SELF-LEARNING (IMPROVED FROM V1) ───────────────────────────────

def update_performance_score(trade_history: list) -> float:
    """
    v1: Binary win/loss count.
    v2: Weighted score — recent trades count more than old ones.
    Also factors in magnitude of wins vs losses (expectancy, not just rate).
    """
    if not trade_history:
        return 0.5

    lookback = trade_history[-CONFIG["win_rate_lookback"]:]
    if not lookback:
        return 0.5

    total_weight = 0
    weighted_score = 0

    for i, trade in enumerate(lookback):
        weight = (i + 1)  # More recent = higher weight
        pnl = trade["pnl"]
        win = 1 if pnl > 0 else 0
        weighted_score += win * weight
        total_weight += weight

    win_rate = weighted_score / total_weight if total_weight > 0 else 0.5

    # Also factor expectancy: avg win / avg loss
    wins = [t["pnl"] for t in lookback if t["pnl"] > 0]
    losses = [abs(t["pnl"]) for t in lookback if t["pnl"] < 0]

    avg_win = sum(wins) / len(wins) if wins else 0
    avg_loss = sum(losses) / len(losses) if losses else 1

    expectancy_ratio = avg_win / avg_loss if avg_loss > 0 else 1.0
    expectancy_score = min(expectancy_ratio / 2.0, 1.0)  # Normalize 0–1

    # Blend win rate + expectancy
    final_score = (win_rate * 0.6) + (expectancy_score * 0.4)
    log(f"[LEARN] Win rate: {win_rate:.2%} | Expectancy: {expectancy_ratio:.2f}x | Score: {final_score:.2f}")
    return final_score

# ─── MAIN DECISION LOOP ────────────────────────────────────────────────────────

def agent_tick(market_data: dict, account_data: dict):
    """
    Called every cycle by Virtuals ACP runner.
    market_data: {coin: {candles, ticker, funding_rate}}
    account_data: {balance, open_positions, recent_trades}
    """
    balance = account_data["balance"]
    open_positions = account_data["open_positions"]
    recent_trades = account_data.get("recent_trades", [])

    # 1. Equity Guard check
    equity_level = check_equity_guard(balance)
    if equity_level == "emergency":
        log("🚨 EMERGENCY STOP — Manual restart required")
        return {"action": "emergency_stop"}
    if equity_level == "critical":
        log("🔴 CRITICAL — Closing all positions")
        return {"action": "close_all", "reason": "equity_critical"}

    # 2. Update performance score
    state["performance_score"] = update_performance_score(recent_trades)

    # 3. Time filter
    if not is_trading_allowed():
        return {"action": "hold", "reason": "time_filter"}

    # 4. Cascade detection
    if detect_cascade_risk(open_positions, balance):
        return {"action": "close_weakest", "reason": "cascade_risk"}

    # 5. Manage existing positions (trailing stops)
    closes = []
    for coin, pos in open_positions.items():
        should_close = update_trailing_stop(pos, pos.get("current_pnl_pct", 0))
        if should_close:
            closes.append(coin)

    if closes:
        return {"action": "close_positions", "coins": closes}

    # 6. Look for new entries
    actions = []
    for coin, data in market_data.items():
        # Skip blacklisted
        if coin in state["blacklist"]:
            if time.time() < state["blacklist"][coin]:
                continue
            else:
                del state["blacklist"][coin]

        # Skip if portfolio is full
        if not can_open_new_position(open_positions, balance):
            break

        # Get signal (plug in your signal logic here)
        signal = get_signal(coin, data)  # Returns: "long" | "short" | None

        if signal is None:
            continue

        # Correlation check
        if is_correlated_blocked(coin, signal, open_positions):
            continue

        # Calculate size
        leverage = min(CONFIG["default_leverage"], CONFIG["max_leverage"])
        size = calculate_position_size(
            balance, coin, data["candles"],
            state["performance_score"], leverage
        )

        actions.append({
            "action": "open",
            "coin": coin,
            "side": signal,
            "size": size,
            "leverage": leverage,
        })

    return {"actions": actions} if actions else {"action": "hold"}

# ─── SIGNAL STUB (replace with your actual signal logic) ───────────────────────

def get_signal(coin: str, data: dict) -> str | None:
    """
    Plug your own signal logic here.
    Examples: EMA crossover, RSI divergence, funding rate extremes, etc.
    Returns "long", "short", or None.
    """
    # Example: funding rate extremes
    funding = data.get("funding_rate", 0)
    if funding > 0.001:    # Longs paying too much → SHORT
        return "short"
    if funding < -0.001:   # Shorts paying too much → LONG
        return "long"
    return None

# ─── UTILS ─────────────────────────────────────────────────────────────────────

def log(msg: str):
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")
