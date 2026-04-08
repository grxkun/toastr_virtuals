"""
SECONDS Agent — Railway Runner
Polls Hyperliquid + runs improved_agent.py logic on a tick loop
"""

import os
import time
import asyncio
import logging
from datetime import datetime, timezone

from improved_agent import agent_tick, state, CONFIG, log

# ─── ENV VARS (set in Railway dashboard) ──────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
VIRTUALS_API_KEY   = os.environ.get("VIRTUALS_API_KEY", "")
HYPERLIQUID_WALLET = os.environ.get("HYPERLIQUID_WALLET", "")
BRAVE_API_KEY      = os.environ.get("BRAVE_API_KEY", "")
GROK_API_KEY       = os.environ.get("GROK_API_KEY", "")

TICK_INTERVAL_SEC  = int(os.environ.get("TICK_INTERVAL_SEC", "30"))  # default 30s loop

# ─── LOGGING ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("seconds")

# ─── TELEGRAM ─────────────────────────────────────────────────────────────────
import urllib.request
import urllib.parse
import json

def send_telegram(msg: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram not configured — skipping notification")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": msg,
            "parse_mode": "HTML"
        }).encode()
        req = urllib.request.Request(url, data=data)
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        logger.error(f"Telegram error: {e}")

# ─── HYPERLIQUID DATA FETCH ────────────────────────────────────────────────────
import urllib.request as req

HL_API = "https://api.hyperliquid.xyz/info"

def hl_post(payload: dict) -> dict:
    data = json.dumps(payload).encode()
    request = req.Request(HL_API, data=data, headers={"Content-Type": "application/json"})
    with req.urlopen(request, timeout=10) as r:
        return json.loads(r.read())

def fetch_account_data() -> dict:
    """Fetch real balance + open positions from Hyperliquid."""
    try:
        resp = hl_post({
            "type": "clearinghouseState",
            "user": HYPERLIQUID_WALLET
        })
        balance = float(resp.get("marginSummary", {}).get("accountValue", CONFIG["initial_balance"]))
        positions_raw = resp.get("assetPositions", [])

        open_positions = {}
        for p in positions_raw:
            pos = p.get("position", {})
            size = float(pos.get("szi", 0))
            if size == 0:
                continue
            coin = pos.get("coin", "")
            entry = float(pos.get("entryPx", 0))
            unrealized_pnl = float(pos.get("unrealizedPnl", 0))
            leverage = int(float(pos.get("leverage", {}).get("value", 10)))
            margin_used = float(pos.get("marginUsed", 0))
            pnl_pct = unrealized_pnl / margin_used if margin_used else 0

            open_positions[coin] = {
                "side": "long" if size > 0 else "short",
                "size": abs(size) * entry,
                "entry": entry,
                "margin": margin_used,
                "leverage": leverage,
                "current_pnl_pct": pnl_pct,
                "peak_pnl_pct": state["open_positions"].get(coin, {}).get("peak_pnl_pct", pnl_pct),
            }

        return {
            "balance": balance,
            "open_positions": open_positions,
            "recent_trades": fetch_recent_trades(),
        }
    except Exception as e:
        logger.error(f"Hyperliquid fetch error: {e}")
        return {
            "balance": state["balance"],
            "open_positions": state["open_positions"],
            "recent_trades": [],
        }

def fetch_recent_trades() -> list:
    """Fetch last 10 closed trades for self-learning."""
    try:
        resp = hl_post({
            "type": "userFills",
            "user": HYPERLIQUID_WALLET,
            "aggregateByTime": False
        })
        trades = []
        for fill in resp[-10:]:
            pnl = float(fill.get("closedPnl", 0))
            trades.append({
                "coin": fill.get("coin", ""),
                "side": fill.get("side", ""),
                "pnl": pnl,
                "timestamp": fill.get("time", 0),
            })
        return trades
    except Exception as e:
        logger.error(f"Trade history fetch error: {e}")
        return []

def fetch_market_data(coins: list) -> dict:
    """Fetch ticker + basic candle data for signal generation."""
    try:
        meta = hl_post({"type": "metaAndAssetCtxs"})
        universe = meta[0].get("universe", [])
        ctxs = meta[1]

        market_data = {}
        for i, asset in enumerate(universe):
            coin = asset.get("name", "")
            if coin not in coins:
                continue
            ctx = ctxs[i] if i < len(ctxs) else {}
            mark_px = float(ctx.get("markPx", 0))
            funding = float(ctx.get("funding", 0))

            market_data[coin] = {
                "price": mark_px,
                "funding_rate": funding,
                "candles": [],  # extend with candle fetch if needed
            }
        return market_data
    except Exception as e:
        logger.error(f"Market data fetch error: {e}")
        return {}

# ─── NEWS CHECK (Brave + Grok) ────────────────────────────────────────────────

def check_news_risk() -> bool:
    """Returns True if macro/crypto news risk detected → pause trading."""
    # Brave: macro event check
    if BRAVE_API_KEY:
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            query = urllib.parse.quote(f"CPI FOMC Federal Reserve crypto news {today}")
            url = f"https://api.search.brave.com/res/v1/news/search?q={query}&count=3&freshness=pd"
            r = req.Request(url, headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "X-Subscription-Token": BRAVE_API_KEY
            })
            with req.urlopen(r, timeout=5) as resp:
                data = json.loads(resp.read())
                results = data.get("results", [])
                high_risk_keywords = ["emergency", "crash", "halted", "hack", "exploit", "ban", "FOMC", "CPI"]
                for result in results:
                    title = result.get("title", "").lower()
                    if any(kw.lower() in title for kw in high_risk_keywords):
                        log(f"[NEWS] High-risk news detected: {result.get('title')}")
                        return True
        except Exception as e:
            logger.error(f"Brave news check error: {e}")

    return False

# ─── VIRTUALS ACP EXECUTION ───────────────────────────────────────────────────

def execute_action(action: dict):
    """
    Send trade action to Virtuals ACP.
    Replace this stub with actual ACP SDK calls.
    """
    action_type = action.get("action")

    if action_type == "emergency_stop":
        msg = "🚨 <b>EMERGENCY STOP</b>\nEquity below 85% threshold.\nManual restart required."
        send_telegram(msg)
        logger.critical("EMERGENCY STOP triggered")

    elif action_type == "close_all":
        reason = action.get("reason", "")
        msg = f"🔴 <b>CLOSE ALL</b>\nReason: {reason}"
        send_telegram(msg)
        logger.warning(f"Close all: {reason}")
        # TODO: acp_client.close_all_positions()

    elif action_type == "close_positions":
        coins = action.get("coins", [])
        msg = f"🔴 <b>CLOSE</b> {', '.join(coins)}\nTrailing stop triggered"
        send_telegram(msg)
        logger.info(f"Closing positions: {coins}")
        # TODO: for coin in coins: acp_client.close_position(coin)

    elif action_type == "hold":
        reason = action.get("reason", "")
        logger.info(f"Hold — {reason}")

    elif "actions" in action:
        for entry in action.get("actions", []):
            coin = entry.get("coin")
            side = entry.get("side")
            size = entry.get("size", 0)
            lev  = entry.get("leverage", 10)
            direction = "↗️ LONG" if side == "long" else "↘️ SHORT"
            msg = (
                f"🟢 <b>OPEN {coin}</b> {direction}\n"
                f"Size: ${size:.2f} · Lev: {lev}x\n"
                f"Balance: ${state['balance']:.2f}"
            )
            send_telegram(msg)
            logger.info(f"Opening {coin} {side} ${size:.2f} {lev}x")
            # TODO: acp_client.open_position(coin, side, size, lev)

# ─── WATCHDOG ─────────────────────────────────────────────────────────────────

def send_heartbeat():
    """Send status to Telegram every 10 minutes."""
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    n_positions = len(state["open_positions"])
    balance = state["balance"]
    score = state["performance_score"]
    mode = state["mode"]

    msg = (
        f"💓 <b>SECONDS HEARTBEAT</b> {now}\n"
        f"💰 Balance: ${balance:.2f}\n"
        f"📂 Positions: {n_positions}/{CONFIG['max_open_positions']}\n"
        f"🧠 Score: {score:.2f} · Mode: {mode.upper()}\n"
        f"⚙️ Tick: {TICK_INTERVAL_SEC}s"
    )
    send_telegram(msg)

# ─── MAIN LOOP ────────────────────────────────────────────────────────────────

WATCHDOG_INTERVAL = 600  # heartbeat every 10 min
last_heartbeat = 0

TOP_COINS = ["BTC", "ETH", "SOL", "BNB", "AVAX", "LINK", "HYPE", "INJ", "OP", "TIA"]

def main():
    global last_heartbeat

    logger.info("🚀 SECONDS Agent starting on Railway")
    logger.info(f"Wallet: {HYPERLIQUID_WALLET[:8]}...{HYPERLIQUID_WALLET[-4:] if HYPERLIQUID_WALLET else 'NOT SET'}")
    logger.info(f"Tick interval: {TICK_INTERVAL_SEC}s")

    send_telegram("🚀 <b>SECONDS v2 ONLINE</b>\nRailway deployment active.\nMonitoring Hyperliquid...")

    while True:
        try:
            # 1. Fetch live data
            account_data = fetch_account_data()
            state["balance"] = account_data["balance"]
            state["open_positions"] = account_data["open_positions"]

            # 2. News risk check
            if check_news_risk():
                from improved_agent import trigger_news_pause
                trigger_news_pause()

            # 3. Fetch market data for top coins not already in positions
            active_coins = list(state["open_positions"].keys())
            scan_coins = [c for c in TOP_COINS if c not in active_coins]
            market_data = fetch_market_data(TOP_COINS)

            # 4. Run agent tick
            result = agent_tick(market_data, account_data)

            # 5. Execute result
            execute_action(result)

            # 6. Heartbeat
            now = time.time()
            if now - last_heartbeat >= WATCHDOG_INTERVAL:
                send_heartbeat()
                last_heartbeat = now

        except Exception as e:
            logger.error(f"Tick error: {e}", exc_info=True)
            send_telegram(f"⚠️ <b>TICK ERROR</b>\n{str(e)[:200]}")

        time.sleep(TICK_INTERVAL_SEC)

if __name__ == "__main__":
    main()
