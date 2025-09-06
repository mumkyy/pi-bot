"""
Pi-Chain (Simple, API-backed)
- One game channel: users post exactly one character following π.
- One status channel: shows progress only (no next-digit spoilers).
- On any mistake: bot replies in the game channel with what was expected and fully resets.
- Digits come from an external API (pi.delivery) fetched lazily in blocks and cached in memory.
- No disk persistence (kept simple). Restarting the bot resets progress.

Setup
1) pip install -U discord.py python-dotenv aiohttp
2) Discord Developer Portal → Bot → enable MESSAGE CONTENT INTENT.
3) Invite with permissions: View Channels, Send Messages, Read Message History, Use Slash Commands.
4) .env:
   DISCORD_TOKEN=your_token_here
   # Optional: instant guild slash-sync while developing
   # GUILD_ID=123456789012345678
5) Run: python main.py

Commands
- /setpi — run in the game channel to bind it (sequence starts at '3', then '.', then digits).
- /setstatus — run in the status channel to bind it.
- /pistatus — use in the status channel; shows index and a short preview only.
- /testapi — quick API check for admins.

Notes
- The API returns digits of π *without a decimal* starting at '3' (i.e., "314159…").
  Global index: 0 -> '3', 1 -> '.', 2+ -> API digits starting at API index 1.
"""

import os
from typing import Dict, Optional

import aiohttp
import asyncio
import discord
from discord import app_commands, Object
from discord.ext import commands
from dotenv import load_dotenv

# ---------------- Configuration ----------------
API_BASE = "https://api.pi.delivery/v1/pi"   # correct endpoint
FETCH_BLOCK = 1000                            # preferred chunk size
API_MAX_CHUNK = 1000                          # API hard limit per request
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=6) # seconds
RETRIES = 2                                   # simple retry on transient errors

# ---------------- In-memory state (per guild) ----------------
# guild_id -> {"pi_channel": int | None, "status_channel": int | None, "index": int}
STATE: Dict[int, Dict[str, Optional[int]]] = {}

class PiDigitCache:
    """Caches fractional digits only (no '3' nor '.'). API[0] == '3'."""
    def __init__(self):
        self.base_offset = 0
        self.buf = ""

    def have(self, start: int, length: int) -> bool:
        rel_start = start - self.base_offset
        rel_end = rel_start + length
        return rel_start >= 0 and rel_end <= len(self.buf)

    def slice(self, start: int, length: int) -> str:
        rel_start = start - self.base_offset
        return self.buf[rel_start:rel_start + length]

    async def _fetch_pi(self, session: aiohttp.ClientSession, start: int, length: int) -> str:
        params = {"start": start, "numberOfDigits": length}
        last_err = None
        for attempt in range(RETRIES + 1):
            try:
                async with session.get(API_BASE, params=params, timeout=HTTP_TIMEOUT) as resp:
                    resp.raise_for_status()
                    data = await resp.json()
                    content = data.get("content", "")
                    if not content:
                        raise RuntimeError("empty content from API")
                    return content
            except Exception as e:
                last_err = e
                if attempt < RETRIES:
                    await asyncio.sleep(0.6 * (attempt + 1))
        raise last_err

    async def ensure(self, session: aiohttp.ClientSession, start: int, length: int) -> None:
        if self.have(start, length):
            return
        fetch_start = start
        fetch_len = min(max(length, FETCH_BLOCK), API_MAX_CHUNK)
        content = await self._fetch_pi(session, fetch_start, fetch_len)
        self.base_offset = fetch_start
        self.buf = content

PI_CACHE = PiDigitCache()

# ---------------- Discord bot setup ----------------
intents = discord.Intents.default()
intents.guilds = True
intents.messages = True
intents.message_content = True  # REQUIRED for reading single-character messages

bot = commands.Bot(command_prefix="!", intents=intents)

def gstate(guild: discord.Guild):
    return STATE.setdefault(guild.id, {"pi_channel": None, "status_channel": None, "index": 0})

# Map global index to expected character:
# 0 -> '3'; 1 -> '.'; >=2 -> API digits beginning at API index 1 (skip leading '3')
async def expected_char(session: aiohttp.ClientSession, global_index: int) -> str:
    if global_index == 0:
        return '3'
    if global_index == 1:
        return '.'
    api_idx = global_index - 1  # shift so global 2 -> API[1] ('1')
    await PI_CACHE.ensure(session, api_idx, 1)
    return PI_CACHE.slice(api_idx, 1)

# ---------------- Slash commands ----------------
@bot.tree.command(name="setpi", description="Bind the π game to this channel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def setpi(interaction: discord.Interaction):
    assert interaction.guild and interaction.channel
    gs = gstate(interaction.guild)
    gs["pi_channel"] = interaction.channel.id
    gs["index"] = 0
    await interaction.response.send_message(
        f"✅ Pi game bound to <#{interaction.channel.id}>. Start with `3`, then `.`")

@bot.tree.command(name="setstatus", description="Bind the status channel to this channel.")
@app_commands.checks.has_permissions(manage_guild=True)
async def setstatus(interaction: discord.Interaction):
    assert interaction.guild and interaction.channel
    gs = gstate(interaction.guild)
    gs["status_channel"] = interaction.channel.id
    await interaction.response.send_message(
        f"✅ Status bound to <#{interaction.channel.id}>. Use /pistatus here only.")

@bot.tree.command(name="pistatus", description="Show progress without revealing the next digit.")
async def pistatus(interaction: discord.Interaction):
    assert interaction.guild
    gs = gstate(interaction.guild)
    # Enforce status-channel-only
    if gs.get("status_channel") and interaction.channel and interaction.channel.id != gs["status_channel"]:
        await interaction.response.send_message(f"Use this in <#{gs['status_channel']}>.", ephemeral=True)
        return

    idx = gs.get("index", 0)
    preview = ""
    if idx > 0:
        preview = "3"
    if idx > 1:
        preview += "."

    add_len = max(0, idx - 2)
    if add_len > 0:
        # Fractional digits start at API index 1
        start = 1
        async with aiohttp.ClientSession() as session:
            await PI_CACHE.ensure(session, start, add_len)
            preview += PI_CACHE.slice(start, add_len)

    short = ("…" + preview[-30:]) if len(preview) > 30 else preview
    await interaction.response.send_message(f"Index: {idx}\nSo far: `{short}`")

@bot.tree.command(name="testapi", description="Test the Pi API connection.")
@app_commands.checks.has_permissions(manage_guild=True)
async def testapi(interaction: discord.Interaction):
    try:
        async with aiohttp.ClientSession() as session:
            await PI_CACHE.ensure(session, 1, 10)  # API[1:11] -> "1415926535"
            sample = PI_CACHE.slice(1, 10)
        await interaction.response.send_message(f"✅ API working! Sample: `{sample}`")
    except Exception as e:
        await interaction.response.send_message(f"❌ API test failed: `{e}`")

# ---------------- Message handler ----------------
@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not isinstance(message.channel, discord.TextChannel):
        return
    g = message.guild
    if g is None:
        return
    gs = gstate(g)
    if not gs.get("pi_channel") or gs["pi_channel"] != message.channel.id:
        return  # not the pi channel

    content = message.content.strip()
    if len(content) != 1:  # only accept single characters
        return

    idx = gs.get("index", 0)
    async with aiohttp.ClientSession() as session:
        try:
            exp = await expected_char(session, idx)
        except Exception:
            await message.reply("⚠️ Temporary digit source error. Try again in a moment.")
            await bot.process_commands(message)
            return

    if content == exp:
        gs["index"] = idx + 1  # advance silently
    else:
        gs["index"] = 0  # reset on mistake
        await message.reply(f"❌ Expected `{exp}` at index {idx}. Restarting — next is `3`.")

    await bot.process_commands(message)

# ---------------- Startup / Slash Sync ----------------
@bot.event
async def on_ready():
    try:
        gid = os.getenv("GUILD_ID")
        if gid:
            g = Object(id=int(gid))
            bot.tree.copy_global_to(guild=g)
            synced = await bot.tree.sync(guild=g)  # instant in your server
            print(f"Synced {len(synced)} commands to guild {gid}.")
        else:
            synced = await bot.tree.sync()         # global sync (slower to appear)
            print(f"Synced {len(synced)} global commands.")
    except Exception as e:
        print("Slash command sync failed:", e)
    print(f"Logged in as {bot.user} (id={bot.user.id})")

if __name__ == "__main__":
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN in .env or environment.")
    bot.run(token)
