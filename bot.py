import os
import sys

sys.dont_write_bytecode = True

from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).parent
COGS_DIR = BASE_DIR / "cogs"
EVOLVED_DIR = BASE_DIR / "evolved"
PREFIX = os.getenv("COMMAND_PREFIX", "!").strip() or "!"


class DarwinBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(PREFIX),
            intents=intents,
            case_insensitive=True,
        )

    async def setup_hook(self) -> None:
        # Load core cogs
        for file in sorted(COGS_DIR.glob("*.py")):
            if file.name.startswith("_"):
                continue
            await self.load_extension(f"cogs.{file.stem}")
            print(f"Loaded cogs.{file.stem}")

        # Load evolved cogs safely so a broken generated cog never blocks startup
        EVOLVED_DIR.mkdir(exist_ok=True)
        for file in sorted(EVOLVED_DIR.glob("*.py")):
            if file.name.startswith("_"):
                continue
            ext = f"evolved.{file.stem}"
            try:
                await self.load_extension(ext)
                print(f"Loaded {ext}")
            except Exception as exc:
                print(f"Skipped broken extension {ext}: {exc}", file=sys.stderr)

    async def process_commands(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        await super().process_commands(message)

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user} (ID: {self.user.id})")


bot = DarwinBot()


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.CommandNotFound) or getattr(error, "handled", False):
        return
    if isinstance(error, commands.NotOwner):
        await ctx.reply("Owner only.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        return
    msg = f"Error: {error}"[:1950]
    await ctx.reply(msg, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "your_discord_bot_token_here":
        raise SystemExit("Error: Set DISCORD_TOKEN in .env before running bot.py")
    bot.run(token)
