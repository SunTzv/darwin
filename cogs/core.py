from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlparse

import discord
import httpx
from discord.ext import commands

from config import settings

logger = logging.getLogger("darwin.core")

MAX_DISCORD_LEN = 1950
LLM_TIMEOUT = 45.0
RETRY_BACKOFF_SECONDS = 1.0
LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "ollama", "host.docker.internal"})

SYSTEM_PROMPT = (
    "You are Darwin, a sharp, concise, helpful Discord bot. "
    "Keep replies brief and conversational unless asked for detail."
)


def _fence_state(text: str) -> str | None:
    """Return the open code-fence language tag if text ends inside a triple-backtick block, else None."""
    open_lang: str | None = None
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```"):
            if open_lang is None:
                open_lang = stripped[3:].strip()
            else:
                open_lang = None
    return open_lang


def split_message(text: str, limit: int = MAX_DISCORD_LEN) -> list[str]:
    """Split long replies cleanly while keeping triple-backtick code fences balanced."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text

    while len(remaining) > limit:
        # Reserve room for a closing "\n```" if we end up inside a fence.
        effective_limit = max(1, limit - 4) if _fence_state(remaining[:limit]) is not None else limit
        window = remaining[:effective_limit]
        min_preferred = int(effective_limit * 0.7)

        split_at = -1
        for sep in ("\n\n", "\n", " "):
            pos = window.rfind(sep, min_preferred)
            if pos > 0:
                split_at = pos
                break
        if split_at <= 0:
            for sep in ("\n\n", "\n", " "):
                pos = window.rfind(sep)
                if pos > 0:
                    split_at = pos
                    break
        if split_at <= 0:
            split_at = effective_limit

        chunk = remaining[:split_at].rstrip()
        rest = remaining[split_at:].lstrip()

        open_lang = _fence_state(chunk)
        if open_lang is not None:
            if len(chunk) + 4 > limit:
                trim_to = max(1, limit - 4)
                chunk = remaining[:trim_to].rstrip()
                rest = remaining[trim_to:].lstrip()
                open_lang = _fence_state(chunk) or open_lang
            chunk = chunk + "\n```"
            if rest:
                rest = f"```{open_lang}\n" + rest

        chunks.append(chunk)
        remaining = rest

    if remaining:
        chunks.append(remaining)
    return chunks


def _redact(text: str, secret: str) -> str:
    if secret and len(secret) >= 8:
        return text.replace(secret, "[REDACTED]")
    return text


def _status_class(status_code: int) -> str:
    if status_code in (401, 403):
        return "auth"
    if status_code == 429:
        return "rate limited"
    if status_code >= 500:
        return "server error"
    return "client error"


async def ask_llm(
    prompt: str,
    *,
    system: str = SYSTEM_PROMPT,
    timeout: float = LLM_TIMEOUT,
) -> str:
    """Call any OpenAI-compatible chat completions endpoint with retry and fallback."""
    api_key = settings.llm_api_key
    base_url = settings.llm_base_url
    primary_model = settings.llm_model
    fallback_raw = settings.llm_fallback_model

    hostname = (urlparse(base_url).hostname or "").lower()
    if not api_key and hostname not in LOCAL_HOSTNAMES:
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

    errors: list[str] = []
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in models:
            is_gemma = model.rsplit("/", 1)[-1].lower().startswith("gemma")
            messages = (
                [{"role": "user", "content": f"{system}\n\n{prompt}"}]
                if is_gemma
                else [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ]
            )
            payload = {"model": model, "messages": messages}

            for attempt in range(2):
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                except httpx.TimeoutException as exc:
                    logger.warning("LLM timeout on %s: %s", model, exc)
                    errors.append(f"{model}: timeout")
                    break
                except httpx.HTTPError as exc:
                    logger.warning("LLM network error on %s: %s", model, exc)
                    errors.append(f"{model}: network error")
                    break

                if resp.status_code >= 400:
                    safe_body = _redact(resp.text[:500].strip(), api_key)
                    cls = _status_class(resp.status_code)
                    logger.warning("LLM HTTP %s on %s (%s): %s", resp.status_code, model, cls, safe_body)
                    if resp.status_code in (401, 403):
                        raise RuntimeError(f"{model}: {cls}")
                    if (resp.status_code == 429 or resp.status_code >= 500) and attempt == 0:
                        await asyncio.sleep(RETRY_BACKOFF_SECONDS)
                        continue
                    errors.append(f"{model}: {cls}")
                    break

                try:
                    data = resp.json()
                    content = data["choices"][0]["message"]["content"]
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    logger.warning("LLM bad response on %s: %s", model, exc)
                    errors.append(f"{model}: bad response")
                    break

                if isinstance(content, list):
                    content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
                content = (content or "").strip()
                if content:
                    return content
                logger.warning("LLM empty response on %s", model)
                errors.append(f"{model}: empty response")
                break

    raise RuntimeError("All LLM models failed — " + "; ".join(errors))


class Core(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._last_chat: dict[int, float] = {}
        self._llm_semaphore = asyncio.Semaphore(settings.llm_max_concurrency)

    def _check_cooldown(self, user_id: int) -> bool:
        now = time.monotonic()
        if len(self._last_chat) > 1000:
            cutoff = now - settings.chat_cooldown_seconds
            self._last_chat = {uid: ts for uid, ts in self._last_chat.items() if ts > cutoff}
        last = self._last_chat.get(user_id, 0.0)
        if now - last < settings.chat_cooldown_seconds:
            return False
        self._last_chat[user_id] = now
        return True

    async def _react_limited(self, message: discord.Message) -> None:
        try:
            await message.add_reaction("⏳")
        except discord.HTTPException:
            pass

    @commands.command(name="ping")
    async def ping(self, ctx: commands.Context) -> None:
        """Reply with WebSocket latency."""
        ms = round(self.bot.latency * 1000)
        await ctx.reply(f"Pong! `{ms}ms`", mention_author=False)

    async def _reply_with_llm(self, target: discord.Message | commands.Context, prompt: str) -> None:
        msg = target.message if isinstance(target, commands.Context) else target
        if self._llm_semaphore.locked():
            await self._react_limited(msg)
            return
        if not self._check_cooldown(msg.author.id):
            await self._react_limited(msg)
            return

        async with self._llm_semaphore:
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
            await ctx.reply(
                f"LLM error: {exc}"[:MAX_DISCORD_LEN],
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None or self.bot.user is None:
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
            await message.reply(
                f"LLM error: {exc}"[:MAX_DISCORD_LEN],
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Core(bot))
