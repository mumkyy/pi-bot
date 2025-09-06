"""
Pi-Chain (Simple, API-backed)
- One game channel: users post exactly one character following π.
- One status channel: shows progress only (no next-digit spoilers).
- On any mistake: bot replies in the game channel with what was expected and fully resets.
- Digits come from an external API (default: pi.delivery) fetched lazily in blocks and cached in memory.
- No disk persistence (kept simple). Restarting the bot resets progress.

Setup
1) pip install -U discord.py python-dotenv aiohttp
2) Create a Discord Application → Bot, enable MESSAGE CONTENT INTENT.
3) Invite with permissions: Read/Send, Read Message History, Use Slash Commands.
4) Add your token to .env: DISCORD_TOKEN=your_token_here
5) Run: python main.py

Commands
- /setpi — run in the game channel to bind it (sequence starts at '3', then '.', then digits).
- /setstatus — run in the status channel to bind it.
- /pistatus — use in the status channel; shows index and a short preview only.

Notes
- We assume the API returns the fractional digits of π (no leading '3' or '.')
  so the sequence is: '3' (index 0), '.' (index 1), then API digits starting at decimal index 0 mapping to global index 2.
- Default API: https://pi.delivery/api/pi?start=<offset>&numberOfDigits=<n>
"""

import os
from typing import Dict, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

# ---------------- Configuration ----------------
API_BASE = "https://pi.delivery/api/pi"  # returns JSON with 'content' holding digits after the decimal
FETCH_BLOCK = 2000  # how many fractional digits to fetch per request

# ---------------- In-memory state (per guild) ----------------
# guild_id -> {"pi_channel": int | None, "status_channel": int | None, "index": int}
STATE: Dict[int, Dict[str, Optional[int]]] = {}

# A simple digit cache for fractional digits only (no '3' nor '.')
class PiDigitCache:
    def __init__(self):
        self.base_offset = 0  # which fractional digit index the cache starts at
        self.buf = ""         # cached fractional digits

    def have(self, start: int, length: int) -> bool:
        # do we have digits for [start, start+length) fractional range?
        rel_start = start - self.base_offset
        rel_end = rel_start + length
        return rel_start >= 0 and rel_end <= len(self.buf)

    def slice(self, start: int, length: int) -> str:
        rel_start = start - self.base_offset
        return self.buf[rel_start:rel_start+length]

    async def ensure(self, session: aiohttp.ClientSession, start: int, length: int) -> None:
        if self.have(start, length):
            return
        # Refill from 'start' to cover at least 'length', but fetch in a bigger block
        fetch_start = start
        fetch_len = max(length, FETCH_BLOCK)
        async with session.get(API_BASE, params={"start": fetch_start, "numberOfDigits": fetch_len}) as resp:
            resp.raise_for_status()
            data = await resp.json()
            content = data.get("content", "")
            if not isinstance(content, str) or not content:
                raise RuntimeError("PI API returned no content")
            self.base_offset = fetch_start
            self.buf = content

PI_CACHE = PiDigitCache()

# ---------------- Discord bot setup ----------------
intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
intents.messages = True

bot = commands.Bot(command_prefix="!", intents=intents)


def gstate(guild: discord.Guild):
    gs = STATE.setdefault(guild.id, {"pi_channel": None, "status_channel": None, "index": 0})
    return gs


# Map the global index to the expected character
# index 0 -> '3'; index 1 -> '.'; index >=2 -> fractional digits[index-2]
async def expected_char(session: aiohttp.ClientSession, global_index: int) -> str:
    if global_index == 0:
        return '3'
    if global_index == 1:
        return '.'
    frac_idx = global_index - 2
    await PI_CACHE.ensure(session, frac_idx, 1)
    return PI_CACHE.slice(frac_idx, 1)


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
        await interaction.response.send_message(
            f"Use this in <#{gs['status_channel']}>.", ephemeral=True)
        return

    idx = gs.get("index", 0)
    # Construct a preview string of what has been correctly typed so far (without fetching ahead)
    # We'll reconstruct safely: for idx <= 2, it's just '3' and maybe '.'
    preview = ""
    if idx > 0:
        preview = "3"
    if idx > 1:
        preview += "."
    # For any additional characters, we must fetch the exact digits already covered (idx-2 length)
    add_len = max(0, idx - 2)
    if add_len > 0:
        # Fetch from 0 fractional offset up to add_len
        async with aiohttp.ClientSession() as session:
            await PI_CACHE.ensure(session, 0, add_len)
            preview += PI_CACHE.slice(0, add_len)

    short = ("…" + preview[-30:]) if len(preview) > 30 else preview
    await interaction.response.send_message(
        f"Index: {idx}\nSo far: `{short}`")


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
            # If API errors, don't advance; politely inform and do not reset progress
            await message.reply("⚠️ Temporary digit source error. Try again in a moment.")
            await bot.process_commands(message)
            return

    if content == exp:
        gs["index"] = idx + 1  # advance silently
    else:
        gs["index"] = 0  # reset on mistake
        await message.reply(f"❌ Expected `{exp}` at index {idx}. Restarting — next is `3`.")

    await bot.process_commands(message)


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands.")
    except Exception as e:
        print("Slash sync failed:", e)
    print(f"Logged in as {bot.user} (id={bot.user.id})")


if __name__ == "__main__":
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN in .env or environment.")
    bot.run(token)