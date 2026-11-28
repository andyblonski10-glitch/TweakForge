#!/usr/bin/env python3
"""
TweakForge Discord bot (Python).

- OAuth2 "Sign in with Discord" for the desktop app (no /verify command).
- /key /status /buy /help for members.
- /issue (owner) and POST /purchase to mint keys.
- HTTP API the app polls.

Token and OAuth client secret are read from this file / environment.
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import random
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

try:
    import aiohttp
    from aiohttp import web
    import discord
    from discord import app_commands
except ImportError as exc:  # noqa: BLE001
    raise SystemExit(
        f"Missing dependency: {exc}\n"
        "Install them first:  pip install -r requirements.txt"
    )

# The Windows console is often cp1252; make prints UTF-8 so no symbol crashes the bot.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ------------------------------------------------------------------ config
BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent


def _load_env(path: Path) -> None:
    """Minimal .env loader so run_bot.bat / the exe pick up .env automatically."""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except Exception:
        pass


_load_env(BASE_DIR / ".env")

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("DISCORD_TOKEN is not set. Add it to .env or your host's variables.")
APP_ID = int(os.environ.get("APP_ID", "1576065356059910144"))
# Developer Portal -> OAuth2 -> Client Secret. Required for the OAuth2 login.
CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
# Public base URL of this bot (used as the OAuth2 redirect host).
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8787").rstrip("/")
PORT = int(os.environ.get("PORT", "8787"))
KEYS_FILE = Path(os.environ.get("KEYS_FILE", str(BASE_DIR / "keys.json"))).resolve()
STORE_URL = os.environ.get("STORE_URL", "https://your-store.example/buy")
DISCORD_INVITE = os.environ.get("DISCORD_INVITE", "https://discord.gg/A79x7FQRK")

# Banner used by the /embed command (bundled into the exe when frozen).
BANNER = (Path(getattr(sys, "_MEIPASS", BASE_DIR)) if getattr(sys, "frozen", False) else BASE_DIR) / "banner.png"

# Shared secret for POST /purchase (your store backend must send it).
PURCHASE_SECRET = os.environ.get("PURCHASE_SECRET", "")
# Comma-separated Discord IDs allowed to use /issue.
ADMIN_IDS = {x.strip() for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
# Optional: sync commands to one guild instantly (handy while setting up).
GUILD_ID = os.environ.get("GUILD_ID", "").strip()

# Must match SECRET in auth.js / keygen.py. 64 hex characters.
_KEY_HEX = os.environ.get("KEY_SECRET_HEX", "").strip()
if len(_KEY_HEX) != 64:
    raise SystemExit("KEY_SECRET_HEX must be 64 hex characters (32 bytes) and match SECRET in auth.js.")
KEY_SECRET = bytes.fromhex(_KEY_HEX)
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
SESSION_TTL = 10 * 60

# state -> {"status", "discord_id", "key", "created"}
sessions: dict[str, dict] = {}


# ------------------------------------------------------------------ keys
def make_key(discord_id) -> str:
    id_bytes = int(discord_id).to_bytes(8, "big")
    mac = hmac.new(KEY_SECRET, id_bytes, hashlib.sha256).digest()[:10]
    raw = base64.b32encode(id_bytes + mac).decode("ascii").rstrip("=")
    return "-".join(raw[i:i + 5] for i in range(0, len(raw), 5))


def make_power_key(discord_id) -> str:
    id_bytes = int(discord_id).to_bytes(8, "big")
    mac = hmac.new(KEY_SECRET, b"powerplan:" + id_bytes, hashlib.sha256).digest()[:10]
    raw = base64.b32encode(id_bytes + mac).decode("ascii").rstrip("=")
    return "-".join(raw[i:i + 5] for i in range(0, len(raw), 5))


def issue_power_key(discord_id, username: str = ""):
    """Attach a Power Plan key to a user without touching their normal license key."""
    discord_id = str(discord_id)
    if not discord_id.isdigit():
        raise ValueError("discord id must be numeric")
    ledger = load_ledger()
    entry = next((e for e in ledger["keys"] if str(e.get("discord_id")) == discord_id), None)
    if entry is None:
        entry = {
            "discord_id": discord_id,
            "key": "",
            "plan": "power",
            "expires": None,
            "created": time.time(),
            "username": username,
        }
        ledger["keys"].append(entry)
    key = make_power_key(discord_id)
    entry["power_key"] = key
    entry["power"] = True
    entry["power_since"] = time.time()
    if username:
        entry["username"] = username
    save_ledger(ledger)
    return key, entry


def load_ledger() -> dict:
    try:
        data = json.loads(KEYS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("keys"), list):
            return data
        if isinstance(data, list):
            return {"keys": data}
    except Exception:
        pass
    return {"keys": []}


def save_ledger(data: dict) -> None:
    tmp = KEYS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(KEYS_FILE)


PLANS = {"weekly": 7, "monthly": 30, "lifetime": None}


def _entry_active(entry) -> bool:
    if entry.get("revoked"):
        return False
    expires = entry.get("expires")
    return expires is None or expires > time.time()


def find_entry(discord_id):
    for entry in load_ledger()["keys"]:
        if str(entry.get("discord_id")) == str(discord_id):
            return entry
    return None


def active_entry(discord_id):
    entry = find_entry(discord_id)
    # A power-only entry has no license key, so it must never count as a license.
    return entry if entry and entry.get("key") and _entry_active(entry) else None


def key_for(discord_id) -> str | None:
    entry = active_entry(discord_id)
    return entry.get("key") if entry else None


def plan_label(entry) -> str:
    plan = (entry.get("plan") or "lifetime").title()
    expires = entry.get("expires")
    if expires is None:
        return f"{plan} — never expires"
    if expires <= time.time():
        return f"{plan} — expired {time.strftime('%Y-%m-%d', time.localtime(expires))}"
    return f"{plan} — expires {time.strftime('%Y-%m-%d', time.localtime(expires))}"


def issue_key(discord_id, plan: str = "monthly", username: str = "", force: bool = False):
    """Create or replace a key. Returns (key, entry)."""
    discord_id = str(discord_id)
    if not discord_id.isdigit():
        raise ValueError("discord id must be numeric")
    plan = plan if plan in PLANS else "monthly"

    data = load_ledger()
    existing = None
    for entry in data["keys"]:
        if str(entry.get("discord_id")) == discord_id:
            existing = entry
            break

    if (
        existing
        and not force
        and _entry_active(existing)
        and (existing.get("plan") or "lifetime") == plan
    ):
        return existing["key"], existing

    days = PLANS[plan]
    entry = {
        "discord_id": discord_id,
        "username": username,
        "key": make_key(discord_id),
        "created": int(time.time()),
        "revoked": False,
        "plan": plan,
        "expires": None if days is None else int(time.time()) + days * 86400,
    }
    data["keys"] = [e for e in data["keys"] if str(e.get("discord_id")) != discord_id] + [entry]
    save_ledger(data)
    return entry["key"], entry


# ------------------------------------------------------------------ sessions
def make_code() -> str:
    return "".join(random.choice(ALPHABET) for _ in range(6))


def prune() -> None:
    now = time.time()
    for code in [c for c, s in sessions.items() if now - s["created"] > SESSION_TTL]:
        sessions.pop(code, None)


def oauth_url(state: str) -> str:
    params = {
        "client_id": str(APP_ID),
        "response_type": "code",
        "scope": "identify",
        "redirect_uri": PUBLIC_URL + "/auth/callback",
        "state": state,
        "prompt": "consent",
    }
    return "https://discord.com/oauth2/authorize?" + urlencode(params)


async def exchange_code(code: str):
    if not CLIENT_SECRET:
        print("[oauth] DISCORD_CLIENT_SECRET is missing in .env")
        return None, "the bot has no client secret configured"
    data = {
        "client_id": str(APP_ID),
        "client_secret": CLIENT_SECRET,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": PUBLIC_URL + "/auth/callback",
    }
    async with aiohttp.ClientSession() as session:
        async with session.post("https://discord.com/api/oauth2/token", data=data) as resp:
            token = await resp.json()
        if "access_token" not in token:
            print(f"[oauth] token exchange failed: {token}")
            return None, token.get("error_description") or token.get("error") or "token exchange failed"
        async with session.get(
            "https://discord.com/api/users/@me",
            headers={"Authorization": f"Bearer {token['access_token']}"},
        ) as resp:
            return await resp.json(), None


# ------------------------------------------------------------------ HTTP API
@web.middleware
async def cors(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "content-type,x-purchase-secret"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    return resp


async def health(_request: web.Request) -> web.Response:
    name = str(bot.user) if bot.user else "offline"
    return web.json_response(
        {
            "ok": True,
            "bot": name,
            "oauth": bool(CLIENT_SECRET),
            "redirect": PUBLIC_URL + "/auth/callback",
        }
    )


async def create_session(_request: web.Request) -> web.Response:
    prune()
    code = make_code()
    sessions[code] = {"status": "pending", "discord_id": "", "key": "", "created": time.time()}
    return web.json_response({"code": code, "url": oauth_url(code)})


async def get_session(request: web.Request) -> web.Response:
    s = sessions.get(request.match_info.get("code", "").upper())
    if not s:
        return web.json_response({"status": "pending"})
    if s["status"] == "ok":
        entry = find_entry(s["discord_id"]) or {}
        return web.json_response(
            {
                "status": "ok",
                "discordId": s["discord_id"],
                "key": s["key"],
                "plan": entry.get("plan"),
                "expires": entry.get("expires"),
            }
        )
    if s["status"] == "no_key":
        return web.json_response({"status": "no_key", "discordId": s["discord_id"]})
    return web.json_response({"status": "pending"})


async def oauth_callback(request: web.Request) -> web.Response:
    code = request.query.get("code", "")
    state = request.query.get("state", "").upper()
    s = sessions.get(state)
    if not code or not s:
        return web.Response(
            text="This login link is invalid or expired. Go back to TweakForge and try again.",
            content_type="text/html",
        )
    user, error = await exchange_code(code)
    if not user:
        print(f"[oauth] login failed: {error}")
        return web.Response(
            text=(
                "<html><body style='font-family:Segoe UI,sans-serif;background:#0b0b0d;color:#f2f2f4;"
                "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
                "<div style='text-align:center;max-width:560px;padding:24px'>"
                "<h1>Discord login failed</h1>"
                f"<p style='color:#c9a96a'>{html.escape(str(error))}</p>"
                "<p>Go back to TweakForge and try again.</p></div></body></html>"
            ),
            content_type="text/html",
        )

    uid = str(user.get("id"))
    s["discord_id"] = uid
    key = key_for(uid)
    if key:
        s["status"] = "ok"
        s["key"] = key
    else:
        s["status"] = "no_key"

    name = html.escape(user.get("global_name") or user.get("username") or uid)
    return web.Response(
        text=(
            "<html><body style='font-family:Segoe UI,sans-serif;background:#0b0b0d;color:#f2f2f4;"
            "display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
            f"<div style='text-align:center'><h1>Signed in as {name}</h1>"
            "<p>You can close this tab and return to TweakForge.</p></div></body></html>"
        ),
        content_type="text/html",
    )


async def purchase(request: web.Request) -> web.Response:
    if not PURCHASE_SECRET or request.headers.get("x-purchase-secret", "") != PURCHASE_SECRET:
        raise web.HTTPUnauthorized(text="unauthorized")
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="bad json")
    discord_id = str(body.get("discordId", "")).strip()
    if not discord_id.isdigit():
        raise web.HTTPBadRequest(text="bad discordId")
    plan = str(body.get("plan", "monthly")).lower()
    key, entry = issue_key(discord_id, plan)
    return web.json_response(
        {
            "ok": True,
            "key": key,
            "plan": entry.get("plan"),
            "expires": entry.get("expires"),
        }
    )


app = web.Application(middlewares=[cors])
app.router.add_get("/health", health)
app.router.add_post("/auth/session", create_session)
app.router.add_get("/auth/session/{code}", get_session)
app.router.add_get("/auth/callback", oauth_callback)
app.router.add_post("/purchase", purchase)

# Local testing only.
if os.environ.get("DEBUG_SIMULATE") == "1":
    async def debug_complete(request: web.Request) -> web.Response:
        body = await request.json()
        s = sessions.get(str(body.get("code", "")).upper())
        if not s:
            return web.json_response({"ok": False, "error": "unknown code"})
        s["discord_id"] = str(body.get("discordId", ""))
        key = key_for(s["discord_id"])
        s["status"] = "ok" if key else "no_key"
        s["key"] = key or ""
        return web.json_response({"ok": True, "status": s["status"]})

    app.router.add_post("/debug/complete", debug_complete)


# ------------------------------------------------------------------ Discord
def build_buy_embed(embed_title: str | None = None, embed_desc: str | None = None):
    """The public /buy and /embed preset:buy card."""
    embed = discord.Embed(
        title=embed_title or "TweakForge",
        description=embed_desc
        or (
            "**Tweak • Optimise • Perform**\n\n"
            "TweakForge is a Windows optimisation suite built for lower latency, "
            "cleaner systems and steadier frame times.\n\n"
            "**What you get**\n"
            "• Every performance, network and privacy tweak\n"
            "• Game profiles with per-game launch settings\n"
            "• A key tied to your Discord account\n"
            "• Updates for as long as your plan is active\n\n"
            "**How it works**\n"
            "1. Pick a plan and complete checkout\n"
            "2. Your key is attached to this Discord account\n"
            "3. Open TweakForge and choose **Sign in with Discord**\n\n"
            "Questions? Open a ticket in the Discord."
        ),
        color=discord.Color(0xEF4444),
    )
    embed.set_footer(text="TweakForge • Official Store")

    files = []
    if BANNER.exists():
        files = [discord.File(str(BANNER), filename="banner.png")]
        embed.set_image(url="attachment://banner.png")

    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label="Buy TweakForge",
            url=STORE_URL,
            style=discord.ButtonStyle.link,
            emoji="🛒",
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Join the Discord",
            url=DISCORD_INVITE,
            style=discord.ButtonStyle.link,
            emoji="💬",
        )
    )
    return embed, files, view


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        @self.tree.command(name="ping", description="Check that the bot is online")
        async def ping_cmd(interaction: discord.Interaction):
            await interaction.response.send_message("Pong 🏓", ephemeral=True)

        @self.tree.command(name="key", description="Show your TweakForge key")
        async def key_cmd(interaction: discord.Interaction):
            try:
                entry = active_entry(interaction.user.id)
            except Exception as exc:  # noqa: BLE001
                print(f"[bot] /key error: {exc}")
                entry = None
            if entry:
                await interaction.response.send_message(
                    f"Your key: `{entry['key']}`\n{plan_label(entry)}", ephemeral=True
                )
                return
            old = find_entry(interaction.user.id)
            if old and old.get("expires") and old["expires"] <= time.time():
                await interaction.response.send_message(
                    f"Your key expired on {time.strftime('%Y-%m-%d', time.localtime(old['expires']))}.\n"
                    f"Buy a new one: {STORE_URL}",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"No key is attached to your account.\nBuy one: {STORE_URL}", ephemeral=True
                )

        @self.tree.command(name="status", description="Check whether you own a TweakForge key")
        async def status_cmd(interaction: discord.Interaction):
            entry = active_entry(interaction.user.id)
            if entry:
                await interaction.response.send_message(f"Active — {plan_label(entry)}", ephemeral=True)
                return
            old = find_entry(interaction.user.id)
            if old and old.get("expires") and old["expires"] <= time.time():
                await interaction.response.send_message(
                    f"Expired — {plan_label(old)}. Buy a new one: {STORE_URL}", ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    f"No key is attached to your account. Buy one: {STORE_URL}", ephemeral=True
                )

        @self.tree.command(name="buy", description="Get TweakForge and your key")
        async def buy_cmd(interaction: discord.Interaction):
            embed, files, view = build_buy_embed()
            if files:
                await interaction.response.send_message(embed=embed, files=files, view=view)
            else:
                await interaction.response.send_message(embed=embed, view=view)

        @self.tree.command(name="help", description="How to sign in and use TweakForge")
        async def help_cmd(interaction: discord.Interaction):
            await interaction.response.send_message(
                "Open TweakForge → **Sign in with Discord** → approve in the browser.\n"
                "You need a key on this Discord account. `/key` shows it, `/status` checks it, "
                f"`/buy` gets one here: {STORE_URL}",
                ephemeral=True,
            )

        @self.tree.command(name="whoami", description="Show your Discord ID and bot access")
        async def whoami_cmd(interaction: discord.Interaction):
            entry = find_entry(interaction.user.id)
            await interaction.response.send_message(
                f"Your ID: `{interaction.user.id}`\n"
                f"Admin: {'yes' if str(interaction.user.id) in ADMIN_IDS else 'no'}\n"
                f"License key: {'yes' if entry and entry.get('key') else 'no'}\n"
                f"Power Plan key: {'yes' if entry and entry.get('power_key') else 'no'}",
                ephemeral=True,
            )

        @self.tree.command(name="embed", description="Send a TweakForge embed (admin only)")
        @app_commands.describe(
            preset="Which embed to send",
            title="Optional title override",
            description="Optional description override",
        )
        @app_commands.choices(
            preset=[
                app_commands.Choice(name="Buy / store", value="buy"),
                app_commands.Choice(name="Info", value="info"),
            ]
        )
        async def embed_cmd(
            interaction: discord.Interaction,
            preset: app_commands.Choice[str] | None = None,
            title: str = "",
            description: str = "",
        ):
            if str(interaction.user.id) not in ADMIN_IDS:
                await interaction.response.send_message(
                    f"Not allowed. Your Discord ID is `{interaction.user.id}` - add it to ADMIN_IDS.",
                    ephemeral=True,
                )
                return

            kind = preset.value if preset else "buy"
            if kind == "buy":
                embed, files, view = build_buy_embed(title or None, description or None)
            else:
                embed = discord.Embed(
                    title=title or "TweakForge",
                    description=description
                    or (
                        "**Tweak • Optimise • Perform**\n\n"
                        "Sign in with Discord from the app.\n\n"
                        "**Commands**\n"
                        "• `/key` — your key and plan\n"
                        "• `/status` — check your access\n"
                        "• `/power` — your Power Plan key\n"
                        "• `/buy` — get TweakForge\n"
                    ),
                    color=discord.Color(0xEF4444),
                )
                embed.set_footer(text="TweakForge")
                files = []
                if BANNER.exists():
                    files = [discord.File(str(BANNER), filename="banner.png")]
                    embed.set_image(url="attachment://banner.png")
                view = discord.ui.View()
                view.add_item(
                    discord.ui.Button(
                        label="Join the Discord",
                        url=DISCORD_INVITE,
                        style=discord.ButtonStyle.link,
                        emoji="💬",
                    )
                )

            if files:
                await interaction.response.send_message(embed=embed, files=files, view=view)
            else:
                await interaction.response.send_message(embed=embed, view=view)

        @self.tree.command(name="issue", description="Issue a key for a Discord user (owner only)")
        @app_commands.describe(discord_id="Numeric Discord user ID", plan="How long the key lasts")
        @app_commands.choices(
            plan=[
                app_commands.Choice(name="Weekly", value="weekly"),
                app_commands.Choice(name="Monthly", value="monthly"),
                app_commands.Choice(name="Lifetime", value="lifetime"),
            ]
        )
        async def issue_cmd(
            interaction: discord.Interaction,
            discord_id: str,
            plan: app_commands.Choice[str] | None = None,
        ):
            if str(interaction.user.id) not in ADMIN_IDS:
                print(f"[bot] /issue denied for {interaction.user.id}; admins={sorted(ADMIN_IDS)}")
                await interaction.response.send_message(
                    f"Not allowed. Your Discord ID is `{interaction.user.id}` - add it to ADMIN_IDS.",
                    ephemeral=True,
                )
                return
            if not discord_id.isdigit():
                await interaction.response.send_message("That isn't a numeric Discord ID.", ephemeral=True)
                return
            try:
                key, entry = issue_key(discord_id, plan.value if plan else "monthly", force=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[bot] /issue failed: {exc}")
                await interaction.response.send_message(f"Issue failed: {exc}", ephemeral=True)
                return
            await interaction.response.send_message(
                f"Key for `{discord_id}`: `{key}`\n{plan_label(entry)}", ephemeral=True
            )

        @self.tree.command(name="power", description="Get your Power Plan key")
        async def power_cmd(interaction: discord.Interaction):
            entry = find_entry(interaction.user.id)
            if entry and entry.get("power_key"):
                await interaction.response.send_message(
                    f"Power Plan key: `{entry['power_key']}`\n"
                    "This unlocks TweakForge Max Power. Keep it private.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"You don't have a Power Plan key yet.\nGet one here: {STORE_URL}",
                    ephemeral=True,
                )

        @self.tree.command(name="powerkey", description="Issue a Power Plan key (owner only)")
        @app_commands.describe(discord_id="Numeric Discord user ID")
        async def powerkey_cmd(interaction: discord.Interaction, discord_id: str):
            if str(interaction.user.id) not in ADMIN_IDS:
                await interaction.response.send_message(
                    f"Not allowed. Your Discord ID is `{interaction.user.id}` - add it to ADMIN_IDS.",
                    ephemeral=True,
                )
                return
            if not discord_id.isdigit():
                await interaction.response.send_message("That isn't a numeric Discord ID.", ephemeral=True)
                return
            try:
                key, entry = issue_power_key(discord_id)
            except Exception as exc:  # noqa: BLE001
                print(f"[bot] /powerkey failed: {exc}")
                await interaction.response.send_message(f"Power key failed: {exc}", ephemeral=True)
                return
            await interaction.response.send_message(
                f"Power Plan key for `{discord_id}`: `{key}`", ephemeral=True
            )

        try:
            if GUILD_ID:
                try:
                    guild = discord.Object(id=int(GUILD_ID))
                    self.tree.copy_global_to(guild=guild)
                    await self.tree.sync(guild=guild)
                    print(f"[bot] commands synced to guild {GUILD_ID} (instant)")
                except ValueError:
                    print("[bot] GUILD_ID is not numeric - skipping guild sync")
            synced = await self.tree.sync()
            print(f"[bot] global commands registered: {len(synced)}")
        except Exception as exc:  # noqa: BLE001
            print(f"[bot] could not register commands: {exc}")


bot = Bot()


@bot.event
async def on_ready():
    print(f"[bot] logged in as {bot.user} ({bot.user.id})")


# ------------------------------------------------------------------ main
async def main():
    print("TweakForge bot starting...")
    print(f"[api] ledger: {KEYS_FILE}")
    print(f"[api] public url: {PUBLIC_URL}")
    print(f"[api] redirect uri: {PUBLIC_URL}/auth/callback")
    print(f"[bot] admins: {len(ADMIN_IDS)} configured")
    print(f"[bot] client secret: {'set' if CLIENT_SECRET else 'MISSING - OAuth2 login will fail'}")
    if not CLIENT_SECRET:
        print("[bot] add DISCORD_CLIENT_SECRET to .env (Developer Portal -> OAuth2 -> Client Secret)")
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"[api] listening on http://127.0.0.1:{PORT}")
    try:
        await bot.start(TOKEN)
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] login failed: {exc}")
        print("[bot] HTTP API still running. Fix TOKEN / internet, then restart.")
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[shutdown] bye")
