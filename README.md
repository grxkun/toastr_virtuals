# SECONDS Agent v2 — Railway Deployment

Autonomous Hyperliquid perp trading agent via Virtuals ACP.

---

## Repo Structure

```
├── main.py              # Railway runner + tick loop
├── improved_agent.py    # Core logic (8 modules)
├── SOUL.md              # Agent personality (Virtuals)
├── AGENTS.md            # Procedural rules (Virtuals)
├── requirements.txt
├── Procfile
├── railway.toml
└── .env.example
```

---

## Deploy to Railway

### 1. Push to GitHub
Make sure all files above are in your repo root.

### 2. Create Railway project
- Go to [railway.app](https://railway.app)
- New Project → Deploy from GitHub repo
- Select your repo

### 3. Set Environment Variables
In Railway Dashboard → your service → **Variables**, add:

| Variable | Value |
|---|---|
| `HYPERLIQUID_WALLET` | Your HL wallet address |
| `VIRTUALS_API_KEY` | From Virtuals dashboard |
| `TELEGRAM_BOT_TOKEN` | From @BotFather on Telegram |
| `TELEGRAM_CHAT_ID` | Your Telegram chat ID |
| `BRAVE_API_KEY` | From brave.com/search/api (optional) |
| `GROK_API_KEY` | From x.ai/api (optional) |
| `TICK_INTERVAL_SEC` | `30` (30 second loop) |

### 4. Set service type to Worker
Railway Dashboard → your service → Settings → **Service Type = Worker**
(Not a web server — no HTTP port needed)

### 5. Deploy
Railway auto-deploys on every push to main branch.

---

## Getting Your Telegram Chat ID

1. Message [@userinfobot](https://t.me/userinfobot) on Telegram
2. It replies with your chat ID
3. Paste that into `TELEGRAM_CHAT_ID`

---

## Monitoring

Railway Dashboard → your service → **Logs** tab shows live tick output.

Telegram will receive:
- 🚀 Startup confirmation
- 🟢 Every position opened
- 🔴 Every position closed
- ⚠️ Equity guard triggers
- 🔒 Blacklist events
- 💓 Heartbeat every 10 minutes

---

## Costs

Railway Hobby plan: **$5/month** — more than enough for a single worker process.

---

## Wiring Virtuals ACP

In `main.py`, find the `execute_action()` function.
Replace the `# TODO: acp_client...` lines with actual Virtuals ACP SDK calls:

```python
from virtuals_sdk import ACPClient
acp = ACPClient(api_key=VIRTUALS_API_KEY)

# Open position
acp.open_position(coin=coin, side=side, size=size, leverage=lev)

# Close position  
acp.close_position(coin=coin)

# Close all
acp.close_all_positions()
```

Refer to [Virtuals ACP docs](https://docs.virtuals.io/acp) for exact method names.
