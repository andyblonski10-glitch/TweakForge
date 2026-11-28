# TweakForge Bot

Discord bot + small HTTP API that powers TweakForge's licensing and "Sign in with Discord" flow.

It does three jobs:

1. **Discord login** — the desktop app asks this bot for an OAuth session, the browser approves, the bot exchanges the code and returns a licence key.
2. **Keys** — `/key`, `/status`, `/issue`, `/buy`, plus a `POST /purchase` endpoint for your store.
3. **Power Plan product** — `/power` hands out the Power Plan key and `/powerkey` issues one.

Everything runs in one process (discord.py gateway + aiohttp web server).

---

## What's in the repo

```
bot.py              the bot + HTTP API
requirements.txt    discord.py + aiohttp
Dockerfile          production image (binds 0.0.0.0, port 8080)
fly.toml            Fly.io config (volume + always-on)
railway.json        Railway config (Dockerfile builder)
banner.png          image used by /buy
.env.example        every variable, no secrets
.gitignore          keeps .env and keys.json out of git
.dockerignore       keeps local junk out of the image
```

Never commit `.env`, `keys.json`, or the bot token.

---

## Run locally

Python 3.12+.

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env      # then fill it in
python bot.py
```

Check it is alive:

```bash
curl http://localhost:8787/health
# {"ok": true, "bot": "Name#1234", "oauth": true, "redirect": "http://localhost:8787/auth/callback"}
```

---

## Environment variables

| Variable | Required | Notes |
|---|---|---|
| `DISCORD_TOKEN` | yes | Developer Portal → Bot → Reset Token |
| `DISCORD_CLIENT_SECRET` | yes for login | Developer Portal → OAuth2 → Client Secret |
| `KEY_SECRET_HEX` | yes | 64 hex chars, must match `SECRET` in the app's `auth.js` |
| `PUBLIC_URL` | yes in production | Public HTTPS URL, no trailing slash, e.g. `https://bot.example.com` |
| `PORT` | no | Defaults to `8787`; Docker sets `8080` |
| `KEYS_FILE` | no | Defaults to `./keys.json`; Docker sets `/data/keys.json` |
| `STORE_URL` | recommended | Where `/buy` and `/power` send people |
| `DISCORD_INVITE` | recommended | Invite link shown in the app |
| `PURCHASE_SECRET` | if using `/purchase` | Store backend sends it as `x-purchase-secret` |
| `ADMIN_IDS` | yes for admin cmds | Comma-separated Discord IDs |
| `GUILD_ID` | optional | Sync slash commands instantly to this guild |
| `APP_ID` | optional | Defaults to the app ID baked into the source |

`KEY_SECRET_HEX` is the same 32-byte secret that signs licence keys. If it does not exactly match the app, every key the bot issues will be rejected.

---

## Discord setup

1. <https://discord.com/developers/applications> → your app.
2. **Bot** → reset the token → put it in `DISCORD_TOKEN`.
3. **OAuth2** → copy **Client Secret** → `DISCORD_CLIENT_SECRET`.
4. **OAuth2 → Redirects** → add exactly:
   ```
   https://YOUR-PUBLIC-URL/auth/callback
   ```
   Keep `http://localhost:8787/auth/callback` too if you test locally.
5. **Bot → Privileged Gateway Intents**: none are needed. Leave them off.
6. Invite the bot with the `bot` and `applications.commands` scopes.

---

## Deploy — Railway (easiest)

1. Create a project from this repo (GitHub or `railway up`).
2. **Variables**: add every required value from the table above.
3. **Volume**: service → Volumes → new volume → mount at `/data`.
   This is what keeps `keys.json` alive across redeploys.
4. **Networking** → Generate Domain → copy `https://...up.railway.app`.
5. Set `PUBLIC_URL` to that domain and redeploy.
6. Public target port: `8080`.
7. Register the redirect URI in Discord (see above).
8. Open `https://.../health` and confirm `"oauth": true`.

Run **one instance only** — OAuth sessions are kept in memory.

---

## Deploy — Fly.io

```bash
fly auth login
# edit fly.toml: set a unique app name
fly launch --no-deploy --copy-config
fly volumes create tweakforge_data --size 1 --region syd
fly secrets set \
  DISCORD_TOKEN=... \
  DISCORD_CLIENT_SECRET=... \
  KEY_SECRET_HEX=... \
  PUBLIC_URL=https://YOUR-APP.fly.dev \
  STORE_URL=... \
  PURCHASE_SECRET=... \
  ADMIN_IDS=...
fly deploy
```

`fly.toml` already forces HTTPS, keeps one machine running and mounts the volume at `/data`.

---

## Deploy — any Docker host

```bash
docker build -t tweakforge-bot .
docker run -d --restart unless-stopped \
  -p 8080:8080 \
  -v /opt/tweakforge:/data \
  -e DISCORD_TOKEN=... \
  -e DISCORD_CLIENT_SECRET=... \
  -e KEY_SECRET_HEX=... \
  -e PUBLIC_URL=https://bot.example.com \
  -e STORE_URL=... \
  -e PURCHASE_SECRET=... \
  -e ADMIN_IDS=... \
  tweakforge-bot
```

Put Caddy or Nginx in front for TLS:

```
bot.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Exposing a home PC directly is not recommended. If you must, use a Cloudflare Tunnel and keep the PC awake.

---

## Commands

| Command | Who | What |
|---|---|---|
| `/key` | member | Their licence key and plan |
| `/status` | member | Active / expired state |
| `/buy` | member | Store embed with banner and buttons |
| `/help` | member | Command list |
| `/power` | member | Their Power Plan key, or the store link |
| `/issue` | admin | Mint/replace a licence key |
| `/powerkey` | admin | Issue a Power Plan key |
| `/embed` | admin | Post the buy/info embed |

---

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Status + whether OAuth is configured |
| `POST` | `/auth/session` | Create an OAuth session, returns `{code, url}` |
| `GET` | `/auth/session/{code}` | The app polls this for the finished key |
| `GET` | `/auth/callback` | Browser lands here after Discord approval |
| `POST` | `/purchase` | Store backend mints a key (`x-purchase-secret`) |

Session codes expire after 10 minutes.

---

## Point the desktop app at this bot

In the app's `auth.js`:

```js
const API_BASE = process.env.TWEAKFORGE_API || 'https://your-bot-domain';
```

Then rebuild the app. `http://127.0.0.1:8787` only works when the bot runs on the same PC as the app.

---

## Security notes

- **Keep this repo private.** `KEY_SECRET_HEX` lets anyone mint valid keys if leaked.
- Reset the bot token if it was ever shared or committed.
- Use the host's secret store, not a committed `.env`.
- Serve over HTTPS only; the OAuth callback carries a code.
- The volume is your licence database — back it up.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `DISCORD_TOKEN is not set` | Add the variable / `.env` |
| `KEY_SECRET_HEX must be 64 hex characters` | Copy `SECRET` from `auth.js` exactly |
| Login page says invalid redirect | The registered URI must match `PUBLIC_URL/auth/callback` exactly |
| `oauth: false` on `/health` | `DISCORD_CLIENT_SECRET` missing |
| Keys stop working after redeploy | Volume not mounted at `/data`, so `keys.json` reset |
| `/key` returns nothing | User has no active entry, or their key expired |
| Slash commands missing | Restart the bot; set `GUILD_ID` for an instant sync |
