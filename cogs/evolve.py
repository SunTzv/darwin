from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

import discord
from discord.ext import commands

from cogs_lint import lint_cog_code
from config import settings
from darwin_agy import (
    DEFAULT_AGY_BIN,
    OAUTH_INSTRUCTIONS,
    configured_agy_bin,
    find_agy_bin,
    run_agy_subprocess,
    scrubbed_env,
    terminate_process_group,
)

logger = logging.getLogger("darwin.evolve")

REPO_ROOT = Path(__file__).resolve().parent.parent
EVOLVED_DIR = REPO_ROOT / "evolved"

MAX_DISCORD_LEN = 1950
INSTALL_TIMEOUT_SECONDS = 120
AGY_INSTALL_URL = "https://antigravity.google/cli/install.sh"
HEARTBEAT_NAME = ".worker.heartbeat"
HEARTBEAT_MAX_AGE = 15.0
JOB_POLL_INTERVAL = 0.25

EVOLVE_PROMPT_TEMPLATE = """You are Antigravity evolving the Darwin Discord bot.

Task:
{prompt}

Strict Rules:
- Create EXACTLY ONE new standalone discord.py 2.x cog file at `evolved/<snake_case_name>.py` (lowercase snake_case, do NOT start with `_`).
- Do NOT modify, create, rename, or delete anything outside `evolved/`.
- Never read `.env` or environment secrets.
- Define a `commands.Cog` subclass and a top-level `async def setup(bot: commands.Bot) -> None:` that calls `await bot.add_cog(...)`.
- Use classic prefix commands (`@commands.command(...)`), NOT slash/app/hybrid commands.
- Do NOT reuse any existing command name or alias: {existing_cmds}
- Only import from the allowlist: discord, discord.ext, asyncio, random, math, re, json, datetime, time, typing, collections, itertools, functools, textwrap, string, enum, dataclasses, httpx, urllib.parse.
- Do NOT use `os`, `open`, `getattr`/`setattr`/`delattr`, `globals`/`locals`/`vars`, `eval`/`exec`/`compile`/`__import__`, `asyncio.create_subprocess*`, or dunder attrs other than `__init__`, `__name__`, `__class__`.
- Run `{python_path} -m py_compile evolved/<your_file>.py` to verify syntax before finishing.
- Reply briefly with the filename you created and the command name(s) added."""


def _clamp(text: str, limit: int = MAX_DISCORD_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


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
    return name


def _resolve_evolved_target(name: str, extensions: set[str] | None = None) -> tuple[str, Path] | None:
    """Resolve a cog name case-insensitively to (stem, path) strictly inside evolved/."""
    clean = _sanitize_name(name)
    if clean is None:
        return None
    root = EVOLVED_DIR.resolve()
    exact = (root / f"{clean}.py").resolve()
    if exact.parent != root:
        return None
    if exact.is_file():
        return exact.stem, exact

    lower = clean.lower()
    if root.is_dir():
        for candidate in sorted(root.glob("*.py")):
            if candidate.name.startswith("_"):
                continue
            if candidate.stem.lower() == lower:
                resolved = candidate.resolve()
                if resolved.parent == root:
                    return resolved.stem, resolved

    if extensions:
        for ext in sorted(extensions):
            if ext.startswith("evolved.") and ext[len("evolved.") :].lower() == lower:
                stem = ext[len("evolved.") :]
                return stem, (root / f"{stem}.py").resolve()

    return clean.lower(), (root / f"{clean.lower()}.py").resolve()


def _snapshot_evolved_bytes(evolved_dir: Path = EVOLVED_DIR) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not evolved_dir.exists():
        return snap
    for path in evolved_dir.glob("*.py"):
        if path.name.startswith("_"):
            continue
        try:
            snap[path.name] = path.read_bytes()
        except OSError:
            continue
    return snap


def _protected_files(repo_root: Path) -> list[Path]:
    files: list[Path] = []
    for name in (
        "bot.py",
        "config.py",
        "cogs_lint.py",
        "darwin_agy.py",
        "sandbox_worker.py",
        "requirements.txt",
        "requirements-dev.txt",
        "Dockerfile",
        "compose.yaml",
    ):
        p = repo_root / name
        if p.is_file():
            files.append(p)
    cogs_dir = repo_root / "cogs"
    if cogs_dir.is_dir():
        files.extend(sorted(p for p in cogs_dir.glob("*.py") if p.is_file()))
    return files


def _iter_repo_files(repo_root: Path) -> set[Path]:
    found: set[Path] = set()
    evolved_root = (repo_root / "evolved").resolve()
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(repo_root)
        if ".git" in rel.parts or "__pycache__" in rel.parts or ".venv" in rel.parts:
            continue
        resolved = path.resolve()
        if resolved == evolved_root or evolved_root in resolved.parents:
            continue
        found.add(path)
    return found


def snapshot_repo_integrity(repo_root: Path) -> tuple[dict[Path, tuple[str, bytes]], set[Path], tuple[int, int] | None]:
    """Snapshot protected files (sha256 + bytes), all non-evolved files, and .env (mtime_ns, size)."""
    protected: dict[Path, tuple[str, bytes]] = {}
    for p in _protected_files(repo_root):
        try:
            data = p.read_bytes()
            protected[p] = (hashlib.sha256(data).hexdigest(), data)
        except OSError:
            continue

    all_files = _iter_repo_files(repo_root)

    env_path = repo_root / ".env"
    env_stat: tuple[int, int] | None = None
    if env_path.is_file():
        st = env_path.stat()
        env_stat = (st.st_mtime_ns, st.st_size)

    return protected, all_files, env_stat


def enforce_repo_integrity(
    repo_root: Path,
    before_protected: dict[Path, tuple[str, bytes]],
    before_files: set[Path],
    before_env: tuple[int, int] | None,
) -> list[str]:
    """Restore modified/deleted protected files, delete new files outside evolved/, and report changes."""
    actions: list[str] = []

    for path, (old_hash, old_bytes) in before_protected.items():
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(old_bytes)
            actions.append(f"restored deleted `{path.relative_to(repo_root)}`")
            continue
        try:
            cur_bytes = path.read_bytes()
        except OSError:
            path.write_bytes(old_bytes)
            actions.append(f"restored unreadable `{path.relative_to(repo_root)}`")
            continue
        if hashlib.sha256(cur_bytes).hexdigest() != old_hash:
            path.write_bytes(old_bytes)
            actions.append(f"reverted modified `{path.relative_to(repo_root)}`")

    after_files = _iter_repo_files(repo_root)
    for extra in sorted(after_files - before_files):
        if extra.name == ".env":
            continue
        try:
            extra.unlink(missing_ok=True)
            actions.append(f"deleted unauthorized `{extra.relative_to(repo_root)}`")
        except OSError as exc:
            actions.append(f"failed to delete `{extra.relative_to(repo_root)}`: {exc}")

    env_path = repo_root / ".env"
    after_env: tuple[int, int] | None = None
    if env_path.is_file():
        st = env_path.stat()
        after_env = (st.st_mtime_ns, st.st_size)
    if after_env != before_env:
        actions.append("WARNING: `.env` mtime/size changed during run")

    return actions


def _worker_is_alive(jobs_dir: Path, max_age: float = HEARTBEAT_MAX_AGE) -> bool:
    hb = jobs_dir / HEARTBEAT_NAME
    if not hb.is_file():
        return False
    try:
        ts = float(hb.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return (time.time() - ts) <= max_age


async def _run_agy_sandbox(
    prompt_text: str,
    *,
    jobs_dir: Path,
    timeout_seconds: float,
    poll_interval: float = JOB_POLL_INTERVAL,
) -> tuple[bool, str, str | None]:
    """Submit a job JSON to the sandbox worker and asynchronously poll for the result JSON."""
    if not jobs_dir.is_dir():
        return False, "", "Sandbox is not running (jobs directory missing)."

    job_id = uuid.uuid4().hex
    job_path = jobs_dir / f"{job_id}.job.json"
    result_path = jobs_dir / f"{job_id}.result.json"
    tmp_path = jobs_dir / f"{job_id}.job.json.tmp"

    payload = {"prompt": prompt_text, "timeout": timeout_seconds}
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    tmp_path.replace(job_path)

    deadline = time.monotonic() + timeout_seconds + 15.0
    try:
        while time.monotonic() < deadline:
            if result_path.is_file():
                try:
                    data = json.loads(result_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    return False, "", f"Sandbox returned invalid result JSON: {exc}"
                finally:
                    result_path.unlink(missing_ok=True)
                ok = bool(data.get("ok"))
                final_text = str(data.get("final_text") or "")
                error = data.get("error")
                return ok, final_text, (str(error) if error else None)
            await asyncio.sleep(poll_interval)
    finally:
        job_path.unlink(missing_ok=True)
        tmp_path.unlink(missing_ok=True)

    return False, "", "Sandbox is not running or timed out waiting for result."


async def _install_agy(env: dict[str, str]) -> tuple[bool, str]:
    """Install the Antigravity CLI (agy) on Linux/macOS using the official installer script."""
    if os.name != "posix":
        return (
            False,
            "`agy` is not installed. On Windows PowerShell, run:\n"
            "`irm https://antigravity.google/cli/install.ps1 | iex`\n"
            + OAUTH_INSTRUCTIONS,
        )

    curl_bin = shutil.which("curl", path=env.get("PATH"))
    bash_bin = shutil.which("bash", path=env.get("PATH"))
    if not curl_bin or not bash_bin:
        return (
            False,
            "`agy` is not installed and `curl`/`bash` are unavailable for auto-install.\n"
            f"Install manually: `curl -fsSL {AGY_INSTALL_URL} | bash`\n"
            + OAUTH_INSTRUCTIONS,
        )

    try:
        proc = await asyncio.create_subprocess_exec(
            bash_bin,
            "-c",
            f"curl -fsSL {AGY_INSTALL_URL} | bash",
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return False, f"Failed to run Antigravity installer: {exc}"

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=INSTALL_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        await terminate_process_group(proc)
        raise
    except TimeoutError:
        await terminate_process_group(proc)
        return False, f"Antigravity installer timed out after {INSTALL_TIMEOUT_SECONDS}s."

    if proc.returncode != 0:
        detail = (stderr_b or stdout_b).decode("utf-8", errors="replace").strip()[:400]
        return (
            False,
            f"Failed to install `agy` (exit {proc.returncode}): {detail or 'unknown error'}\n"
            f"Try manually: `curl -fsSL {AGY_INSTALL_URL} | bash`",
        )

    installed = find_agy_bin(DEFAULT_AGY_BIN, env)
    if not installed:
        return (
            False,
            "Installer finished, but `agy` still isn't on PATH (`~/.local/bin`). "
            "Set `EVOLVE_AGY_BIN` in `.env` or check your shell PATH.\n"
            + OAUTH_INSTRUCTIONS,
        )

    logger.info("Installed agy at %s. Run `agy login` to complete OAuth setup.", installed)
    return True, f"Installed `agy` at `{installed}`.\n{OAUTH_INSTRUCTIONS}"


async def _safe_edit_or_reply(status: discord.Message, ctx: commands.Context, content: str) -> None:
    clamped = _clamp(content)
    try:
        await status.edit(content=clamped, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        await ctx.reply(clamped, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


class Evolve(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._evolve_lock = asyncio.Lock()
        self._undo_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if settings.evolve_mode == "sandbox":
            jobs_dir = Path(settings.evolve_jobs_dir)
            if _worker_is_alive(jobs_dir):
                logger.info("Evolve mode: sandbox (worker heartbeat OK at %s)", jobs_dir)
            else:
                logger.warning("Evolve mode: sandbox (worker not yet reachable at %s)", jobs_dir)
            return

        logger.warning(
            "EVOLVE_MODE=local: `agy` runs directly in the bot host/user context and can read .env and process environment. "
            "Use EVOLVE_MODE=sandbox with Docker Compose for real isolation."
        )
        env = scrubbed_env()
        agy_bin = configured_agy_bin(settings.evolve_agy_bin)
        if find_agy_bin(agy_bin, env) is None:
            logger.warning(
                "`%s` not found. %s",
                agy_bin,
                "It will auto-install on first `evolve`, then run `agy login` for OAuth."
                if agy_bin == DEFAULT_AGY_BIN
                else "Install it or fix EVOLVE_AGY_BIN in .env.",
            )

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not await self.bot.is_owner(ctx.author):
            raise commands.NotOwner("Owner only.")
        return True

    def _restore_evolved_files(
        self,
        before_bytes: dict[str, bytes],
        modified_files: list[str],
        new_files: list[str],
    ) -> list[str]:
        restored: list[str] = []
        for name in new_files:
            p = EVOLVED_DIR / name
            if p.exists():
                p.unlink(missing_ok=True)
                restored.append(f"deleted `{name}`")
        for name in modified_files:
            if name in before_bytes:
                (EVOLVED_DIR / name).write_bytes(before_bytes[name])
                restored.append(f"restored `{name}`")
        return restored

    @commands.group(name="evolve", invoke_without_command=True, case_insensitive=True)
    async def evolve(self, ctx: commands.Context, *, prompt: str = "") -> None:
        """Run Antigravity (agy) to write a new cog into evolved/ and hot-load it."""
        prompt = prompt.strip()
        if not prompt:
            await ctx.reply(
                "Usage: `evolve <what to build>` | `evolve list` | `evolve status` | `evolve undo <name>`",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if self._evolve_lock.locked():
            await ctx.reply(
                "Already evolving another cog. Try again in a moment.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        async with self._evolve_lock:
            is_sandbox = settings.evolve_mode == "sandbox"

            if is_sandbox:
                jobs_dir = Path(settings.evolve_jobs_dir)
                if not _worker_is_alive(jobs_dir):
                    await ctx.reply(
                        "Sandbox is not running. Start it with `docker compose up -d sandbox` (check `evolve status`).",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
            else:
                env = scrubbed_env()
                agy_bin = configured_agy_bin(settings.evolve_agy_bin)
                if find_agy_bin(agy_bin, env) is None and agy_bin == DEFAULT_AGY_BIN:
                    status = await ctx.reply(
                        "`agy` is not installed yet — installing Antigravity CLI...",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    async with ctx.channel.typing():
                        _, install_msg = await _install_agy(env)
                    await _safe_edit_or_reply(status, ctx, install_msg)
                    return

            existing_names: set[str] = set()
            for cmd in self.bot.commands:
                existing_names.add(cmd.name)
                existing_names.update(cmd.aliases)
            existing_cmds = ", ".join(sorted(existing_names)) or "(none)"

            EVOLVED_DIR.mkdir(exist_ok=True)
            before_bytes = _snapshot_evolved_bytes(EVOLVED_DIR)
            timeout_seconds = settings.evolve_timeout_seconds

            repo_snap = None if is_sandbox else snapshot_repo_integrity(REPO_ROOT)

            agent_prompt = EVOLVE_PROMPT_TEMPLATE.format(
                prompt=prompt,
                existing_cmds=existing_cmds,
                python_path="python3" if is_sandbox else (sys.executable or "python3"),
            )

            status = await ctx.reply(
                f"Running Antigravity (`agy`, mode=`{settings.evolve_mode}`) to evolve...",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

            async with ctx.channel.typing():
                if is_sandbox:
                    ok, final_text, err = await _run_agy_sandbox(
                        agent_prompt,
                        jobs_dir=Path(settings.evolve_jobs_dir),
                        timeout_seconds=timeout_seconds,
                    )
                else:
                    ok, final_text, err = await run_agy_subprocess(
                        agent_prompt,
                        cwd=REPO_ROOT,
                        timeout_seconds=timeout_seconds,
                        agy_bin=settings.evolve_agy_bin,
                    )

            integrity_notes: list[str] = []
            if repo_snap is not None:
                integrity_notes = enforce_repo_integrity(REPO_ROOT, *repo_snap)
                if integrity_notes:
                    logger.warning("Repo integrity guard triggered: %s", "; ".join(integrity_notes))

            after_bytes = _snapshot_evolved_bytes(EVOLVED_DIR)
            new_files = sorted(name for name in after_bytes if name not in before_bytes)
            deleted_files = sorted(name for name in before_bytes if name not in after_bytes)
            modified_files = sorted(
                name for name in after_bytes if name in before_bytes and after_bytes[name] != before_bytes[name]
            )
            changed_files = [(name, True) for name in new_files] + [(name, False) for name in modified_files]

            deleted_restored = self._restore_evolved_files(before_bytes, deleted_files, [])
            if deleted_restored:
                integrity_notes.extend(deleted_restored)
                logger.warning("Restored deleted evolved cog(s): %s", ", ".join(deleted_restored))

            integrity_suffix = (
                "\nIntegrity guard: " + ", ".join(integrity_notes) if integrity_notes else ""
            )

            if not ok:
                restored = self._restore_evolved_files(before_bytes, modified_files, new_files)
                restore_note = f"\nRolled back: {', '.join(restored)}" if restored else ""
                await _safe_edit_or_reply(status, ctx, (err or "Evolution failed.") + restore_note + integrity_suffix)
                return

            if not changed_files:
                hint = f"\n{final_text[:400]}" if final_text else ""
                await _safe_edit_or_reply(
                    status,
                    ctx,
                    f"`agy` finished but didn't create or update a cog in `evolved/`.{hint}{integrity_suffix}",
                )
                return

            loaded_notes: list[str] = []
            failed_notes: list[str] = []
            importlib.invalidate_caches()

            for filename, is_new in changed_files:
                target = EVOLVED_DIR / filename
                cog_stem = target.stem
                ext_name = f"evolved.{cog_stem}"

                try:
                    code = target.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    restored = self._restore_evolved_files(
                        before_bytes,
                        [] if is_new else [filename],
                        [filename] if is_new else [],
                    )
                    failed_notes.append(f"`{filename}`: unreadable ({exc}); {', '.join(restored)}")
                    continue

                valid, reason = lint_cog_code(code)
                if not valid:
                    restored = self._restore_evolved_files(
                        before_bytes,
                        [] if is_new else [filename],
                        [filename] if is_new else [],
                    )
                    failed_notes.append(f"`{filename}` rejected ({reason}); {', '.join(restored)}")
                    continue

                try:
                    if not is_new and ext_name in self.bot.extensions:
                        await self.bot.reload_extension(ext_name)
                        action = "Reloaded"
                    else:
                        sys.modules.pop(ext_name, None)
                        await self.bot.load_extension(ext_name)
                        action = "Loaded"
                except Exception as exc:
                    restored = self._restore_evolved_files(
                        before_bytes,
                        [] if is_new else [filename],
                        [filename] if is_new else [],
                    )
                    if is_new:
                        sys.modules.pop(ext_name, None)
                    failed_notes.append(
                        f"`{ext_name}` failed to {'load' if is_new else 'reload'} ({exc}); {', '.join(restored)}"
                    )
                    continue

                new_cmds = sorted(
                    cmd.name
                    for cmd in self.bot.commands
                    if cmd.cog is not None and cmd.cog.__module__ == ext_name
                )
                cmd_info = f" (commands: {', '.join(f'`{c}`' for c in new_cmds)})" if new_cmds else ""
                loaded_notes.append(
                    f"{action} `{ext_name}` (`evolved/{filename}`){cmd_info} — undo: `evolve undo {cog_stem}`"
                )

            summary = "\n".join([*loaded_notes, *failed_notes]) + integrity_suffix
            await _safe_edit_or_reply(status, ctx, summary)

    @evolve.command(name="list")
    async def evolve_list(self, ctx: commands.Context) -> None:
        """List loaded evolved cogs and their commands."""
        evolved_exts = sorted(ext for ext in self.bot.extensions if ext.startswith("evolved."))
        if not evolved_exts:
            await ctx.reply("No evolved cogs loaded.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            return

        lines: list[str] = []
        for ext in evolved_exts:
            cmds = sorted(
                cmd.name for cmd in self.bot.commands if cmd.cog is not None and cmd.cog.__module__ == ext
            )
            cmd_str = ", ".join(f"`{c}`" for c in cmds) if cmds else "(no commands)"
            lines.append(f"- `{ext}`: {cmd_str}")

        await ctx.reply(
            _clamp("\n".join(lines)),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @evolve.command(name="status")
    async def evolve_status(self, ctx: commands.Context) -> None:
        """Show evolve mode and whether the sandbox worker or local agy is reachable."""
        if settings.evolve_mode == "sandbox":
            jobs_dir = Path(settings.evolve_jobs_dir)
            alive = _worker_is_alive(jobs_dir)
            state = "reachable" if alive else "NOT running"
            msg = f"Mode: `sandbox` — worker {state} (`{jobs_dir}`)."
        else:
            env = scrubbed_env()
            agy_bin = configured_agy_bin(settings.evolve_agy_bin)
            found = find_agy_bin(agy_bin, env)
            state = f"found at `{found}`" if found else "NOT installed"
            msg = f"Mode: `local` — `{agy_bin}` {state}."

        await ctx.reply(msg, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @evolve.command(name="undo")
    async def evolve_undo(self, ctx: commands.Context, name: str) -> None:
        """Unload and remove an evolved cog from evolved/."""
        if self._evolve_lock.locked():
            await ctx.reply(
                "Evolve in progress — try `evolve undo` again once it finishes.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        async with self._undo_lock:
            resolved = _resolve_evolved_target(name, set(self.bot.extensions))
            if resolved is None:
                await ctx.reply(
                    "Invalid cog name.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            clean, target = resolved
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
