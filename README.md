# darwin

> *a Discord bot that writes its own commands when you ask it to.*

A tiny, clone-and-run self-evolving Discord bot in Python 3.11+ (`discord.py`). Server-only (DMs are ignored), no database, no slash command boilerplate, no extra fluff — just clone, drop in your keys, and run.

---

## What it does

- **`ping`** — checks latency (`!ping` or `@darwin ping`)
- **`chat`** — talk to whatever LLM you plug in (`!chat <msg>` or just `@darwin <msg>`), with per-user cooldown and concurrency limits
- **`evolve <prompt>`** — owner-only. runs **Antigravity (`agy`)** to write a standalone cog into `evolved/`, lints it with an allowlist AST check (also re-checked on boot), backs up existing cogs for rollback, and hot-loads/reloads it.
  - **`evolve list`** — shows loaded evolved cogs and their commands
  - **`evolve status`** — shows `EVOLVE_MODE` and whether `sandbox` / `agy` is reachable
  - **`evolve undo <name>`** — unloads and deletes an evolved cog

> **Heads up:** the AST allowlist lint (`cogs_lint.py`) is best-effort to reduce accidents — **not** a sandbox. Real isolation comes from running `agy` in the separate `sandbox` container (`EVOLVE_MODE=sandbox`), which has no `.env`, no bot secrets, and no access to the repo. In `EVOLVE_MODE=local`, `agy` runs on your host and can read `.env` and the process environment.

---

## Setup (Local)

Requires **Python 3.11+**.

```bash
git clone https://github.com/SunTzv/darwin.git
cd darwin
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Open `.env` and fill in `DISCORD_TOKEN` plus your LLM details. Any OpenAI-compatible endpoint works:

- **Gemini:** `LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai` · `LLM_MODEL=gemini-3.5-flash-lite` (optional comma-separated `LLM_FALLBACK_MODEL`, defaults to `gemma-4-31b-it`; leave blank to disable fallback)
- **OpenAI / OpenRouter / Ollama:** just swap the base URL and model

Turn on **Message Content Intent** in the [Discord Developer Portal](https://discord.com/developers/applications) or the bot won't see commands.

```bash
python bot.py
```

If `agy` isn't installed yet in `local` mode, the first `evolve` call installs it (Linux/macOS) and tells you to run `agy login` for Google OAuth.

---

## Docker (Recommended for `evolve`)

`compose.yaml` runs two hardened services (`cap_drop: [ALL]`, `pids_limit`, `mem_limit`, `no-new-privileges`):
- **`darwin`** (`bot` target) — holds `DISCORD_TOKEN` / `LLM_*`, has **no `agy` binary**
- **`sandbox`** (`sandbox` target) — runs `agy`, holds **no secrets or repo files**, mounts only `./evolved:/work/evolved`, `agy_auth`, and a shared `jobs` volume

```bash
cp .env.example .env
# fill in DISCORD_TOKEN and LLM_* in .env
docker compose up -d --build
docker compose exec -it sandbox agy login   # one-time Google OAuth
docker compose logs -f
```

Using **Podman** instead (no Docker daemon needed)?

```bash
podman build --target bot --build-arg HOST_UID=$(id -u) --build-arg HOST_GID=$(id -g) -t darwin-bot .
podman build --target sandbox --build-arg HOST_UID=$(id -u) --build-arg HOST_GID=$(id -g) -t darwin-sandbox .
podman volume create darwin_jobs
podman volume create darwin_agy_auth

podman run -d --name darwin-sandbox --init --userns=keep-id \
  -v ./evolved:/work/evolved:Z \
  -v darwin_agy_auth:/home/darwin/.gemini \
  -v darwin_jobs:/jobs \
  darwin-sandbox

podman run -d --name darwin --init --userns=keep-id \
  --env-file .env -e EVOLVE_MODE=sandbox -e EVOLVE_JOBS_DIR=/jobs \
  -v ./evolved:/app/evolved:Z \
  -v darwin_jobs:/jobs \
  darwin-bot

podman exec -it darwin-sandbox agy login   # one-time Google OAuth
```

- Using Ollama on your Linux host? Set `LLM_BASE_URL=http://host.docker.internal:11434/v1`.
- Non-1000 host UID/GID with Docker? Build with `HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose up -d --build` (don't use `UID`, it's readonly in bash).
- On Fedora/RHEL with SELinux enforcing, `:Z` on `./evolved` (already shown in the Podman commands above) lets the container write generated cogs.

---

## Tests

```bash
pip install -r requirements-dev.txt && pytest
```

---

## Layout

```text
bot.py            # entry point, logging, boot-time lint, error handler
config.py         # loads .env into frozen Settings and pops secrets from os.environ
cogs_lint.py      # best-effort allowlist AST linter for evolved cogs
darwin_agy.py     # shared agy subprocess, stream-json parsing, env scrubbing
sandbox_worker.py # stdlib-only worker polling /jobs inside the sandbox container
cogs/core.py      # ping, chat, @mention listener, rate limits, fence-aware splitting
cogs/evolve.py    # owner-only evolve, list, status, undo, backup & integrity guard
evolved/          # where generated cogs live (gitignored, linted & safe-loaded on boot)
tests/            # pytest suite
Dockerfile        # multi-target build (bot & sandbox)
compose.yaml      # two-service hardened sandbox layout
```

---

<sub>much love to **Pappu** — Pappu was emotion, darwin is just its cleaner public reflection.</sub>
