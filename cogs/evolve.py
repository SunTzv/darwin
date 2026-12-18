import ast
import asyncio
import importlib
import re
import sys
from pathlib import Path

import discord
from discord.ext import commands

from cogs.core import ask_llm

EVOLVED_DIR = Path(__file__).resolve().parent.parent / "evolved"

BLOCKED_IMPORTS = {"subprocess", "pty", "ctypes"}
BLOCKED_CALLS = {"eval", "exec", "compile", "__import__"}
BLOCKED_OS_ATTRS = {"system", "popen", "execv", "execl", "execlp", "execvp", "spawnl", "spawnv"}

EVOLVE_SYSTEM_PROMPT = """You write standalone discord.py 2.x cogs.
Rules:
- Output ONLY raw Python code. No markdown fences, no explanation before or after.
- Define exactly one `commands.Cog` subclass and an `async def setup(bot: commands.Bot) -> None:` function that calls `await bot.add_cog(...)`.
- Use classic prefix commands (`@commands.command(...)`), NOT slash/app/hybrid commands.
- Do not use databases, `subprocess`, `os.system`, `os.popen`, `eval`, `exec`, or write files outside `evolved/`.
- Do not collide with existing command names listed in the prompt.
"""


MAX_DISCORD_LEN = 1950


def _clamp(text: str, limit: int = MAX_DISCORD_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    match = re.search(r"```(?:python|py)?[ \t]*\r?\n(.*?)\r?\n?```", stripped, flags=re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return stripped


def _slugify(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    slug = "_".join(words[:3]).strip("_")
    if not slug:
        slug = "feature"
    if slug[0].isdigit():
        slug = f"cog_{slug}"
    return slug[:32].rstrip("_")


def _sanitize_name(raw: str) -> str | None:
    name = raw.strip()
    if name.startswith("evolved."):
        name = name[len("evolved.") :]
    if name.endswith(".py"):
        name = name[:-3]
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", name):
        return None
    if name.startswith("_"):
        return None
    return name.lower()


def _resolve_evolved_path(name: str) -> Path | None:
    clean = _sanitize_name(name)
    if clean is None:
        return None
    root = EVOLVED_DIR.resolve()
    target = (root / f"{clean}.py").resolve()
    if target.parent != root:
        return None
    return target


def validate_cog_code(code: str) -> tuple[bool, str]:
    """Parse with ast.parse, confirm async setup(bot), and reject obvious unsafe calls."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"Syntax error on line {exc.lineno}: {exc.msg}"

    has_setup = any(
        isinstance(node, ast.AsyncFunctionDef) and node.name == "setup"
        for node in tree.body
    )
    if not has_setup:
        return False, "Missing top-level `async def setup(bot)` function."

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in BLOCKED_IMPORTS:
                    return False, f"Blocked import: `{root_mod}`"
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_mod = node.module.split(".")[0]
            if root_mod in BLOCKED_IMPORTS:
                return False, f"Blocked import: `{root_mod}`"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_CALLS:
                return False, f"Blocked call: `{node.func.id}()`"
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "os"
                and node.func.attr in BLOCKED_OS_ATTRS
            ):
                return False, f"Blocked call: `os.{node.func.attr}()`"

    return True, ""


def _extract_cog_class_name(code: str) -> str | None:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if (isinstance(base, ast.Attribute) and base.attr == "Cog") or (
                    isinstance(base, ast.Name) and base.id == "Cog"
                ):
                    return node.name
    return None


class Evolve(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._lock = asyncio.Lock()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not await self.bot.is_owner(ctx.author):
            raise commands.NotOwner("Owner only.")
        return True

    def _unique_name(self, base: str) -> str:
        candidate = base
        idx = 2
        while (EVOLVED_DIR / f"{candidate}.py").exists() or f"evolved.{candidate}" in self.bot.extensions:
            candidate = f"{base}_{idx}"
            idx += 1
        return candidate

    @commands.group(name="evolve", invoke_without_command=True, case_insensitive=True)
    async def evolve(self, ctx: commands.Context, *, prompt: str = "") -> None:
        """Ask the LLM to write a new cog into evolved/ and hot-load it."""
        prompt = prompt.strip()
        if not prompt:
            await ctx.reply(
                "Usage: `evolve <what to build>` or `evolve undo <name>`",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if self._lock.locked():
            await ctx.reply(
                "Already evolving another cog. Try again in a moment.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        async with self._lock:
            existing_names: set[str] = set()
            for cmd in self.bot.commands:
                existing_names.add(cmd.name)
                existing_names.update(cmd.aliases)
            existing_cmds = sorted(existing_names)
            user_prompt = (
                f"Create a new discord.py cog for this request:\n{prompt}\n\n"
                f"Existing command names (do not reuse): {', '.join(existing_cmds) or '(none)'}"
            )

            status = await ctx.reply(
                "Evolving...",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            try:
                async with ctx.channel.typing():
                    raw = await ask_llm(user_prompt, system=EVOLVE_SYSTEM_PROMPT, timeout=90.0)
            except Exception as exc:
                await status.edit(
                    content=_clamp(f"LLM error: {exc}"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            code = _strip_code_fences(raw)
            ok, reason = validate_cog_code(code)
            if not ok:
                await status.edit(
                    content=_clamp(f"Rejected generated cog: {reason}"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            class_name = _extract_cog_class_name(code)
            base_name = _slugify(class_name or prompt)
            name = self._unique_name(base_name)
            EVOLVED_DIR.mkdir(exist_ok=True)
            target = EVOLVED_DIR / f"{name}.py"
            ext_name = f"evolved.{name}"

            target.write_text(code + "\n", encoding="utf-8")
            importlib.invalidate_caches()
            try:
                # Clear any stale module cache before loading
                sys.modules.pop(ext_name, None)
                await self.bot.load_extension(ext_name)
            except Exception as exc:
                target.unlink(missing_ok=True)
                sys.modules.pop(ext_name, None)
                await status.edit(
                    content=_clamp(f"Failed to load `{ext_name}` (rolled back): `{exc}`"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            new_cmds = sorted(
                cmd.name for cmd in self.bot.commands if cmd.cog is not None and cmd.cog.__module__ == ext_name
            )
            cmd_info = f" Commands: {', '.join(f'`{c}`' for c in new_cmds)}" if new_cmds else ""
            await status.edit(
                content=_clamp(
                    f"Evolved and loaded `{ext_name}` (`evolved/{name}.py`).{cmd_info}\n"
                    f"Undo with: `evolve undo {name}`"
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @evolve.command(name="undo")
    async def evolve_undo(self, ctx: commands.Context, name: str) -> None:
        """Unload and remove an evolved cog from evolved/."""
        async with self._lock:
            target = _resolve_evolved_path(name)
            if target is None:
                await ctx.reply(
                    "Invalid cog name.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            clean = target.stem
            ext_name = f"evolved.{clean}"
            unloaded = False
            removed = False

            if ext_name in self.bot.extensions:
                try:
                    await self.bot.unload_extension(ext_name)
                    unloaded = True
                except Exception as exc:
                    await ctx.reply(
                        _clamp(f"Failed to unload `{ext_name}`: `{exc}`"),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return

            sys.modules.pop(ext_name, None)

            if target.is_file():
                target.unlink()
                removed = True

            if not unloaded and not removed:
                await ctx.reply(
                    _clamp(f"No evolved cog named `{clean}` found."),
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            actions = []
            if unloaded:
                actions.append("unloaded")
            if removed:
                actions.append(f"deleted `evolved/{clean}.py`")
            await ctx.reply(
                _clamp(f"Done: {' and '.join(actions)} (`{ext_name}`)."),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Evolve(bot))
