import ast
import asyncio
import importlib
import json
import os
import re
import shutil
import signal
import sys
from pathlib import Path

import discord
from discord.ext import commands

REPO_ROOT = Path(__file__).resolve().parent.parent
EVOLVED_DIR = REPO_ROOT / "evolved"

MAX_DISCORD_LEN = 1950
DEFAULT_AGY_BIN = "agy"
DEFAULT_TIMEOUT_SECONDS = 300
INSTALL_TIMEOUT_SECONDS = 120
AGY_INSTALL_URL = "https://antigravity.google/cli/install.sh"

BLOCKED_IMPORTS = {"subprocess", "pty", "ctypes"}
BLOCKED_CALLS = {"eval", "exec", "compile", "__import__"}
BLOCKED_OS_ATTRS = {"system", "popen", "execv", "execl", "execlp", "execvp", "spawnl", "spawnv"}
AUTH_ERROR_MARKERS = ("login", "sign in", "unauthenticated", "not authenticated", "credential", "oauth", "401")

OAUTH_INSTRUCTIONS = (
    "Complete Antigravity OAuth setup once on the host/container:\n"
    "1. Run `agy login` in your terminal (over SSH/headless/Docker it prints a URL to open in your browser).\n"
    "2. Sign in with your Google account.\n"
    "3. Re-run `evolve <prompt>`."
)

EVOLVE_PROMPT_TEMPLATE = """You are Antigravity evolving the Darwin Discord bot in {repo_root}.

Task:
{prompt}

Strict Rules:
- Create EXACTLY ONE new standalone discord.py 2.x cog file inside `evolved/<snake_case_name>.py` (do NOT start the filename with `_`, use lowercase snake_case).
- Do NOT modify, create, rename, or delete anything outside `evolved/`. Never touch `bot.py`, `cogs/`, `.env`, `requirements.txt`, or docs.
- Never read `.env` or environment secrets.
- Define a `commands.Cog` subclass and a top-level `async def setup(bot: commands.Bot) -> None:` that calls `await bot.add_cog(...)`.
- Use classic prefix commands (`@commands.command(...)`), NOT slash/app/hybrid commands.
- Do NOT reuse any existing command name or alias: {existing_cmds}
- Avoid databases, `subprocess`, `pty`, `ctypes`, `eval`, `exec`, `compile`, `__import__`, and `os.system`/`popen`/`exec*`/`spawn*`.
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


def _scrubbed_env() -> dict[str, str]:
    """Minimal env for agy so DISCORD_TOKEN and LLM_API_KEY aren't leaked into the subprocess."""
    home = os.environ.get("HOME") or str(Path.home())
    local_bin = str(Path(home) / ".local" / "bin")
    raw_path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    parts = [p for p in raw_path.split(os.pathsep) if p]
    if local_bin not in parts:
        parts.insert(0, local_bin)
    return {
        "HOME": home,
        "PATH": os.pathsep.join(parts),
        "LANG": os.environ.get("LANG") or "C.UTF-8",
    }


def _configured_agy_bin() -> str:
    raw = os.getenv("EVOLVE_AGY_BIN", DEFAULT_AGY_BIN).strip() or DEFAULT_AGY_BIN
    return os.path.expanduser(raw)


def _find_agy_bin(agy_bin: str, env: dict[str, str]) -> str | None:
    if os.path.sep in agy_bin or (os.path.altsep and os.path.altsep in agy_bin):
        return agy_bin if os.path.isfile(agy_bin) and os.access(agy_bin, os.X_OK) else None
    return shutil.which(agy_bin, path=env.get("PATH"))


def _parse_timeout_seconds() -> int:
    raw = os.getenv("EVOLVE_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(raw)
        return value if value > 0 else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def _looks_like_auth_error(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in AUTH_ERROR_MARKERS)


def _parse_agy_stream(lines: list[str]) -> tuple[bool, str, str | None]:
    """Parse agy --output-format stream-json lines -> (status_ok, final_text, error_msg)."""
    result_obj: dict | None = None
    text_parts: list[str] = []

    for raw in lines:
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        evt = obj.get("event")
        if evt == "step_update":
            su = obj.get("step_update")
            if isinstance(su, dict) and su.get("step_type") == "agent_response":
                delta = su.get("text_delta")
                if isinstance(delta, str):
                    text_parts.append(delta)
        elif evt == "result":
            res = obj.get("result")
            if isinstance(res, dict):
                result_obj = res

    if result_obj is not None:
        status = str(result_obj.get("status", "")).upper()
        ok = status == "SUCCESS" or not status
        error_msg = result_obj.get("error")
        if not error_msg and not ok:
            error_msg = f"agy returned status={status}"
        text = str(result_obj.get("response") or "".join(text_parts)).strip()
        return ok, text, (str(error_msg) if error_msg else None)

    return True, "".join(text_parts).strip(), None


def _snapshot_evolved_files() -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    if not EVOLVED_DIR.exists():
        return snap
    for path in EVOLVED_DIR.glob("*.py"):
        if path.name.startswith("_"):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        snap[path.name] = (st.st_size, st.st_mtime_ns)
    return snap


async def _terminate_process_group(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    if proc.returncode is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace)
    except TimeoutError:
        try:
            os.killpg(pgid, signal.SIGKILL)
            await proc.wait()
        except ProcessLookupError:
            pass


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
        await _terminate_process_group(proc)
        raise
    except TimeoutError:
        await _terminate_process_group(proc)
        return False, f"Antigravity installer timed out after {INSTALL_TIMEOUT_SECONDS}s."

    if proc.returncode != 0:
        detail = (stderr_b or stdout_b).decode("utf-8", errors="replace").strip()[:400]
        return (
            False,
            f"Failed to install `agy` (exit {proc.returncode}): {detail or 'unknown error'}\n"
            f"Try manually: `curl -fsSL {AGY_INSTALL_URL} | bash`",
        )

    installed = _find_agy_bin(DEFAULT_AGY_BIN, env)
    if not installed:
        return (
            False,
            "Installer finished, but `agy` still isn't on PATH (`~/.local/bin`). "
            "Set `EVOLVE_AGY_BIN` in `.env` or check your shell PATH.\n"
            + OAUTH_INSTRUCTIONS,
        )

    print(f"[evolve] Installed agy at {installed}. Run `agy login` to complete OAuth setup.")
    return True, f"Installed `agy` at `{installed}`.\n{OAUTH_INSTRUCTIONS}"


async def _run_agy(prompt_text: str, *, timeout_seconds: int) -> tuple[bool, str, str | None]:
    """Run Antigravity (agy) non-interactively in a scrubbed env with process-group timeout."""
    env = _scrubbed_env()
    agy_bin = _configured_agy_bin()
    resolved = _find_agy_bin(agy_bin, env)

    if resolved is None:
        return (
            False,
            "",
            f"`{agy_bin}` not found. Install Antigravity CLI (`curl -fsSL {AGY_INSTALL_URL} | bash`) "
            "or set `EVOLVE_AGY_BIN` in `.env`.",
        )

    cmd = [
        resolved,
        "-p",
        prompt_text,
        "--output-format",
        "stream-json",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--print-timeout",
        f"{timeout_seconds}s",
    ]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        return (
            False,
            "",
            f"`{agy_bin}` not found. Install Antigravity CLI (`curl -fsSL {AGY_INSTALL_URL} | bash`) "
            "or set `EVOLVE_AGY_BIN` in `.env`.",
        )
    except OSError as exc:
        return False, "", f"Failed to start `{agy_bin}`: {exc}"

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds + 10)
    except asyncio.CancelledError:
        await _terminate_process_group(proc)
        raise
    except TimeoutError:
        await _terminate_process_group(proc)
        return False, "", f"`agy` timed out after {timeout_seconds}s."

    stdout_lines = stdout_b.decode("utf-8", errors="replace").splitlines()
    stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
    status_ok, final_text, error_msg = _parse_agy_stream(stdout_lines)

    if proc.returncode != 0 or not status_ok:
        detail = error_msg or stderr_text[:400] or f"exit code {proc.returncode}"
        msg = f"`agy` failed: {detail}"
        if _looks_like_auth_error(f"{detail}\n{stderr_text}"):
            msg += f"\n\n{OAUTH_INSTRUCTIONS}"
        return False, final_text, msg

    return True, final_text, None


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
            if root_mod == "os":
                for alias in node.names:
                    if alias.name in BLOCKED_OS_ATTRS:
                        return False, f"Blocked import: `os.{alias.name}`"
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


async def _safe_edit_or_reply(status: discord.Message, ctx: commands.Context, content: str) -> None:
    clamped = _clamp(content)
    try:
        await status.edit(content=clamped, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        await ctx.reply(clamped, mention_author=False, allowed_mentions=discord.AllowedMentions.none())


class Evolve(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._lock = asyncio.Lock()

    async def cog_load(self) -> None:
        env = _scrubbed_env()
        agy_bin = _configured_agy_bin()
        if _find_agy_bin(agy_bin, env) is None:
            print(
                f"[evolve] `{agy_bin}` not found. "
                + (
                    "It will auto-install on first `evolve`, then run `agy login` for OAuth."
                    if agy_bin == DEFAULT_AGY_BIN
                    else "Install it or fix EVOLVE_AGY_BIN in .env."
                ),
                file=sys.stderr,
            )

    async def cog_check(self, ctx: commands.Context) -> bool:
        if not await self.bot.is_owner(ctx.author):
            raise commands.NotOwner("Owner only.")
        return True

    @commands.group(name="evolve", invoke_without_command=True, case_insensitive=True)
    async def evolve(self, ctx: commands.Context, *, prompt: str = "") -> None:
        """Run Antigravity (agy) to write a new cog into evolved/ and hot-load it."""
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
            env = _scrubbed_env()
            agy_bin = _configured_agy_bin()
            if _find_agy_bin(agy_bin, env) is None and agy_bin == DEFAULT_AGY_BIN:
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
            before = _snapshot_evolved_files()
            timeout_seconds = _parse_timeout_seconds()

            agent_prompt = EVOLVE_PROMPT_TEMPLATE.format(
                repo_root=REPO_ROOT,
                prompt=prompt,
                existing_cmds=existing_cmds,
                python_path=sys.executable or "python3",
            )

            status = await ctx.reply(
                "Running Antigravity (`agy`) to evolve...",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )

            async with ctx.channel.typing():
                ok, final_text, err = await _run_agy(agent_prompt, timeout_seconds=timeout_seconds)

            after = _snapshot_evolved_files()
            new_files = sorted(name for name in after if name not in before)
            modified_files = sorted(name for name in after if name in before and after[name] != before[name])
            changed_files = [(name, True) for name in new_files] + [(name, False) for name in modified_files]

            if not ok:
                for name in new_files:
                    (EVOLVED_DIR / name).unlink(missing_ok=True)
                await _safe_edit_or_reply(status, ctx, err or "Evolution failed.")
                return

            if not changed_files:
                hint = f"\n{final_text[:400]}" if final_text else ""
                await _safe_edit_or_reply(
                    status,
                    ctx,
                    f"`agy` finished but didn't create or update a cog in `evolved/`.{hint}",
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
                    failed_notes.append(f"`{filename}`: unreadable ({exc})")
                    continue

                valid, reason = validate_cog_code(code)
                if not valid:
                    if is_new:
                        target.unlink(missing_ok=True)
                        failed_notes.append(f"`{filename}` rejected & removed: {reason}")
                    else:
                        failed_notes.append(f"`{filename}` rejected (not reloaded): {reason}")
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
                    if is_new:
                        target.unlink(missing_ok=True)
                        sys.modules.pop(ext_name, None)
                        failed_notes.append(f"`{ext_name}` failed to load (rolled back): `{exc}`")
                    else:
                        failed_notes.append(f"`{ext_name}` failed to reload: `{exc}`")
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

            summary = "\n".join([*loaded_notes, *failed_notes])
            await _safe_edit_or_reply(status, ctx, summary)

    @evolve.command(name="undo")
    async def evolve_undo(self, ctx: commands.Context, name: str) -> None:
        """Unload and remove an evolved cog from evolved/."""
        async with self._lock:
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
