# darwin — repo flow

How everything in `darwin` fits together, start to finish.

```text
bot.py            # entry point, prefix, extension loader, global error handler
cogs/core.py      # ping, chat, @mention listener, ask_llm helper
cogs/evolve.py    # owner-only evolve (via Antigravity `agy`) & evolve undo + AST checks
evolved/          # runtime-generated cogs (gitignored, safe-loaded on boot)
```

---

## High-level flow

```mermaid
flowchart TD
    A["python bot.py"] --> B["Load .env + init DarwinBot"]
    B --> C["setup_hook: load cogs/*.py"]
    C --> D["setup_hook: load evolved/*.py (try/except per file)"]
    D --> E["Discord message arrives"]
    E --> F{"Matches prefix or @mention command?"}
    F -- Yes --> G["Run command (ping / chat / evolve / evolved cog)"]
    F -- No --> H{"Bot @mentioned with text?"}
    H -- Yes --> I["on_message -> ask_llm -> reply"]
    H -- No --> J["Ignore"]
```

---

## 1. Startup (`bot.py`)

1. Sets `sys.dont_write_bytecode = True` so hot-loaded or deleted `evolved/*.py` files never leave stale `.pyc` files behind.
2. Calls `load_dotenv()` at import time; inside `if __name__ == "__main__":`, checks that `DISCORD_TOKEN` is set (exits immediately if missing or still the placeholder).
3. Creates `DarwinBot` with:
   - `intents.message_content = True`
   - `command_prefix=commands.when_mentioned_or(PREFIX)` (default `!`)
   - `case_insensitive=True`
4. **Server-only:** `process_commands` returns immediately when `message.guild is None`, so DMs are silently ignored across all commands (including evolved cogs).
5. `setup_hook()` loads extensions in order:
   - Every non-`_` file in `cogs/` (`cogs.core`, `cogs.evolve`), failing fast on errors (not wrapped in `try/except`).
   - Every non-`_` file in `evolved/`, each wrapped in `try/except` so a broken generated cog is skipped instead of crashing boot.
6. `on_command_error` ignores `CommandNotFound` and already-handled errors, replies `Owner only.` on `commands.NotOwner`, and replies with a 1950-char clamped error message using `AllowedMentions.none()`.

---

## 2. Commands & `@mention` chat (`cogs/core.py`)

- **`ping`**: replies with `Pong! <latency>ms`.
- **`chat <prompt>`**: sends typing indicator, calls `ask_llm(prompt)`, splits replies at clean boundaries (`\n\n`, `\n`, space) to `<= 1950` chars (hard-split at `1950` if no separator fits), and sends them with mentions disabled.
- **`on_message` listener**:
  1. Ignores bots, DMs (`message.guild is None`), and messages that don't mention the bot.
  2. Checks `await self.bot.get_context(message)` — if `ctx.command is not None`, it returns immediately so `@darwin ping` doesn't reply twice.
  3. Strips `<@id>` / `<@!id>` from the message. If anything is left, sends it through `ask_llm` just like `chat`.

---

## 3. LLM helper & fallback (`ask_llm` in `cogs/core.py`)

1. Reads `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, and optional comma-separated `LLM_FALLBACK_MODEL` from `.env`.
   - Defaults: `gemini-3.5-flash-lite` with fallback `gemma-4-31b-it` on Gemini's OpenAI-compatible endpoint.
2. Checks `urlparse(base_url).hostname`:
   - If `LLM_API_KEY` is missing, only allows `localhost`, `127.0.0.1`, `::1`, `ollama`, or `host.docker.internal`.
3. Builds the ordered model list `[primary, *fallbacks]` (deduplicated) and loops through them using `httpx.AsyncClient(timeout=timeout)` (default `45.0s`, applied per model request inside the loop):
   - For `gemma*` models (matching the segment after `/` for provider-prefixed IDs like `google/gemma-4-31b-it`), folds the system prompt into the user message instead of sending a separate `system` role.
   - Posts to `<base_url>/chat/completions`.
   - On HTTP `401` or `403`, stops fallback immediately and raises an auth error (redacting `LLM_API_KEY` if echoed in the response body).
   - On other HTTP errors, network errors, malformed/non-JSON responses, or empty responses, records the per-model error and moves to the next model.
   - Returns the first non-empty reply, or raises a combined `RuntimeError` listing every model's failure.

---

## 4. `evolve <prompt>` (`cogs/evolve.py`)

Owner-only group command (`case_insensitive=True`). Non-owners hit `cog_check`, which explicitly raises `commands.NotOwner("Owner only.")`.

1. On bot load (`cog_load`), logs a warning if `agy` isn't found on `PATH` (without blocking startup).
2. Fails fast if `self._lock` is already held (guards against overlapping runs).
3. If `EVOLVE_AGY_BIN` is the default `agy` and isn't found on the scrubbed `PATH`, auto-installs it via `curl -fsSL https://antigravity.google/cli/install.sh | bash` (Linux/macOS, 120s timeout) and replies with the one-time `agy login` OAuth steps (stops so you can sign in).
4. Collects all registered command **names and aliases** into `existing_cmds` so `agy` avoids collisions.
5. Snapshots existing non-`_` `.py` files in `evolved/` with `(size, mtime_ns)`.
6. Spawns **Antigravity (`agy`)** directly via `asyncio.create_subprocess_exec` (never `shell=True`, own session via `start_new_session=True`):
   - Flags: `-p <prompt> --output-format stream-json --dangerously-skip-permissions --disable-slash-commands --print-timeout <N>s`.
   - Scrubbed env containing only `HOME`, `PATH` (ensuring `~/.local/bin` is included), and `LANG` — so `DISCORD_TOKEN` and `LLM_API_KEY` are never passed to the subprocess.
   - Configurable via `EVOLVE_AGY_BIN` (supports `~`, default `agy`) and `EVOLVE_TIMEOUT_SECONDS` (default `300`).
   - Kills the entire process group (`SIGTERM`, then `SIGKILL`) on timeout **or** `asyncio.CancelledError`.
   - If `agy` fails with an auth/login error, appends the `agy login` OAuth setup steps.
7. Diffs `evolved/*.py` against the pre-run snapshot to find **new** and **modified** files.
   - If `agy` failed or timed out, deletes only partial **new** files created during the run (never deletes pre-existing cogs) and reports the error.
   - If nothing changed, reports `agy`'s short summary.
8. Calls `importlib.invalidate_caches()` and validates each changed file with `validate_cog_code`:
   - Parses Python syntax with `ast.parse`.
   - Confirms a top-level `async def setup(bot)` exists.
   - Rejects obvious unsafe imports/calls (`subprocess`, `pty`, `ctypes`, `eval`, `exec`, `compile`, `__import__`, `from os import ...` and `os.<attr>()` for `system`, `popen`, `execv`, `execl`, `execlp`, `execvp`, `spawnl`, `spawnv`).
   - *Note: this is a basic sanity check, not a sandbox.*
9. Loads new files with `load_extension` (deleting and rolling back on failure) and reloads modified loaded files with `reload_extension` (leaving pre-existing files on disk on failure).
   - Replies via `_safe_edit_or_reply` (falls back to `ctx.reply` if the status message was deleted), listing loaded extension names, `new_cmds` (`cmd.cog.__module__ == ext_name`), and the matching `evolve undo <name>` command.

---

## 5. `evolve undo <name>` (`cogs/evolve.py`)

1. Accepts `name`, `name.py`, or `evolved.name` (matched case-insensitively against files in `evolved/` and loaded `evolved.*` extensions).
2. Waits on `self._lock`, then runs `_resolve_evolved_target` inside the lock to validate the identifier and confirm the resolved path stays strictly inside `evolved/` (blocks `../` and `_`-prefixed names).
3. Still under `self._lock`:
   - If loaded in `self.bot.extensions`, calls `await self.bot.unload_extension(ext_name)` (returns early without deleting the file if unloading raises).
   - Pops `ext_name` from `sys.modules` so re-evolving the same name later loads fresh code.
   - Deletes `evolved/<name>.py` if present.
4. Replies with what was unloaded/deleted (or reports that nothing matched), clamped to 1950 chars with mentions disabled.
