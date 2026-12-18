import os
import re

import discord
import httpx
from discord.ext import commands

MAX_DISCORD_LEN = 1950
LLM_TIMEOUT = 45.0
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemma-4-31b-it"

SYSTEM_PROMPT = (
    "You are Darwin, a sharp, concise, helpful Discord bot. "
    "Keep replies brief and conversational unless asked for detail."
)


def split_message(text: str, limit: int = MAX_DISCORD_LEN) -> list[str]:
    """Split long replies at clean boundaries without exceeding Discord's message limit."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        split_at = -1
        for sep in ("\n\n", "\n", " "):
            pos = window.rfind(sep)
            if pos > 0:
                split_at = pos
                break
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def ask_llm(prompt: str, *, system: str = SYSTEM_PROMPT) -> str:
    """Call any OpenAI-compatible chat completions endpoint with optional fallback model."""
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = (os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL).rstrip("/")
    primary_model = os.getenv("LLM_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    fallback_raw = os.getenv("LLM_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip()

    if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
        raise RuntimeError("Set LLM_API_KEY in .env first.")

    models = [primary_model]
    for m in fallback_raw.split(","):
        m = m.strip()
        if m and m not in models:
            models.append(m)

    url = f"{base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        for model in models:
            is_gemma = model.lower().startswith("gemma")
            messages = (
                [{"role": "user", "content": f"{system}\n\n{prompt}"}]
                if is_gemma
                else [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ]
            )
            payload = {"model": model, "messages": messages}

            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                last_error = RuntimeError(f"LLM request failed ({model}): {exc}")
                continue

            if resp.status_code >= 400:
                detail = resp.text[:300].strip()
                last_error = RuntimeError(f"LLM API error ({model}, {resp.status_code}): {detail}")
                continue

            data = resp.json()
            try:
                content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                last_error = RuntimeError(f"Unexpected LLM response format ({model}): {exc}")
                continue

            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
            content = (content or "").strip()
            if content:
                return content
            last_error = RuntimeError(f"LLM returned an empty response ({model}).")

    raise last_error or RuntimeError("All configured LLM models failed.")


class Core(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.command(name="ping")
    async def ping(self, ctx: commands.Context) -> None:
        """Reply with WebSocket latency."""
        ms = round(self.bot.latency * 1000)
        await ctx.reply(f"Pong! `{ms}ms`", mention_author=False)

    async def _reply_with_llm(self, target: discord.Message | commands.Context, prompt: str) -> None:
        async with target.channel.typing():
            reply = await ask_llm(prompt)
        chunks = split_message(reply)
        if not chunks:
            await target.reply("...", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return
        await target.reply(chunks[0], mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        for chunk in chunks[1:]:
            await target.channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="chat")
    async def chat(self, ctx: commands.Context, *, prompt: str) -> None:
        """Chat with the configured LLM."""
        try:
            await self._reply_with_llm(ctx, prompt)
        except Exception as exc:
            await ctx.reply(f"LLM error: {exc}", mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.bot.user is None:
            return
        if self.bot.user not in message.mentions:
            return

        # Skip if this @mention already invokes a registered command (e.g. `@Darwin ping`)
        ctx = await self.bot.get_context(message)
        if ctx.command is not None:
            return

        cleaned = re.sub(rf"<@!?{self.bot.user.id}>", "", message.content).strip()
        if not cleaned:
            return

        try:
            await self._reply_with_llm(message, cleaned)
        except Exception as exc:
            await message.reply(f"LLM error: {exc}", mention_author=False, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Core(bot))
