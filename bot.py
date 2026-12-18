import logging
import sys
import uuid
from pathlib import Path

if sys.version_info < (3, 11):
    raise SystemExit(
        f"Error: darwin requires Python 3.11+ (detected {sys.version_info.major}.{sys.version_info.minor})."
    )

sys.dont_write_bytecode = True

import discord
from discord.ext import commands

from cogs_lint import lint_cog_code
from config import settings

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("darwin")

BASE_DIR = Path(__file__).parent
COGS_DIR = BASE_DIR / "cogs"
EVOLVED_DIR = BASE_DIR / "evolved"


class DarwinBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(settings.command_prefix),
            intents=intents,
            case_insensitive=True,
        )

    async def setup_hook(self) -> None:
        # Load core cogs (fail fast on core errors)
        for file in sorted(COGS_DIR.glob("*.py")):
            if file.name.startswith("_"):
                continue
            await self.load_extension(f"cogs.{file.stem}")
            logger.info("Loaded cogs.%s", file.stem)

        # Lint and safely load evolved cogs so a broken or disallowed cog never blocks boot
        EVOLVED_DIR.mkdir(exist_ok=True)
        for file in sorted(EVOLVED_DIR.glob("*.py")):
            if file.name.startswith("_"):
                continue
            ext = f"evolved.{file.stem}"
            try:
                code = file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning("Skipped unreadable evolved cog %s: %s", ext, exc)
                continue

            ok, reason = lint_cog_code(code)
            if not ok:
                logger.warning("Skipped evolved cog %s (lint failed): %s", ext, reason)
                continue

            try:
                await self.load_extension(ext)
                logger.info("Loaded %s", ext)
            except Exception as exc:
                logger.warning("Skipped broken extension %s: %s", ext, exc)

    async def process_commands(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        await super().process_commands(message)

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")


bot = DarwinBot()


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    if isinstance(error, commands.CommandNotFound) or getattr(error, "handled", False):
        return
    if isinstance(error, commands.NotOwner):
        # Ignore silently for evolve commands
        if ctx.command is not None and ctx.command.root_parent is None and ctx.command.name == "evolve":
            return
        if ctx.command is not None and ctx.command.root_parent is not None and ctx.command.root_parent.name == "evolve":
            return
        await ctx.reply("Owner only.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        return
    if isinstance(error, commands.CommandOnCooldown):
        retry = max(1, round(error.retry_after))
        await ctx.reply(
            f"Slow down — try again in {retry}s.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(
            f"Missing argument: `{error.param.name}`.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    if isinstance(error, commands.BadArgument):
        await ctx.reply(
            f"Invalid argument: {str(error)[:200]}",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    err_id = uuid.uuid4().hex[:8]
    original = error.original if isinstance(error, commands.CommandInvokeError) else error
    logger.error(
        "Command error [%s] in %s: %s",
        err_id,
        ctx.command.qualified_name if ctx.command else "unknown",
        original,
        exc_info=(type(original), original, original.__traceback__),
    )
    await ctx.reply(
        f"Something went wrong (ref: `{err_id}`).",
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )


if __name__ == "__main__":
    if not settings.discord_token or settings.discord_token == "your_discord_bot_token_here":
        raise SystemExit("Error: Set DISCORD_TOKEN in .env before running bot.py")
    bot.run(settings.discord_token)
