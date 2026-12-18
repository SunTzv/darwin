# darwin

> *a Discord bot that writes its own commands when you ask it to.*

A tiny, clone-and-run self-evolving Discord bot in Python (`discord.py`). Server-only (DMs are ignored), no database, no slash command boilerplate, no extra fluff — just clone, drop in your keys, and run.

---

## What it does

- **`ping`** — checks latency (`!ping` or `@darwin ping`)
- **`chat`** — talk to whatever LLM you plug in (`!chat <msg>` or just `@darwin <msg>`)
- **`evolve <prompt>`** — owner-only. runs **Antigravity (`agy`)** in a scrubbed-env subprocess to write a fresh standalone cog into `evolved/`, checks it with `ast.parse` (and catches obvious dumb stuff), and hot-loads it on the spot. broke something or bored of it? **`evolve undo <name>`** unloads and deletes it.

> **Heads up:** `evolve` runs **Antigravity (`agy`)** and executes agent-generated Python directly on your host. If `agy` isn't installed yet, the first `evolve` call installs it automatically (Linux/macOS) and tells you to run `agy login` for Google OAuth. The AST check is only a basic sanity check, not a sandbox — keep it owner-only.

---

## Setup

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

That's it.

## Docker

`agy` is baked into the image, `./evolved` is bind-mounted so generated cogs persist across rebuilds, and `agy_auth` persists your Antigravity OAuth session.

```bash
cp .env.example .env
# fill in DISCORD_TOKEN and LLM_* in .env
docker compose up -d --build
docker compose exec -it darwin agy login   # one-time Google OAuth
docker compose logs -f
```

Using **Podman** instead (no Docker daemon needed)?

```bash
podman build --build-arg UID=$(id -u) --build-arg GID=$(id -g) -t darwin .
podman run -d --name darwin --init --userns=keep-id \
  --env-file .env \
  -v ./evolved:/app/evolved:Z \
  -v darwin_agy_auth:/home/darwin/.gemini \
  darwin
podman exec -it darwin agy login   # one-time Google OAuth
podman logs -f darwin
```

- Using Ollama on your Linux host? Set `LLM_BASE_URL=http://host.docker.internal:11434/v1`.
- Non-1000 host UID/GID with Docker? Build with `UID=$(id -u) GID=$(id -g) docker compose up -d --build` so `./evolved` stays writable.
- On Fedora/RHEL with SELinux enforcing, `:Z` on `./evolved:/app/evolved:Z` (already shown in the Podman command above) lets the container write generated cogs.

---

## Layout

```text
bot.py            # entry point + safe extension loading
cogs/core.py      # ping, chat, @mention listener, LLM helper
cogs/evolve.py    # owner-only evolve (via agy) & evolve undo
evolved/          # where generated cogs live (gitignored, safe-loaded on boot)
Dockerfile        # python-slim + non-root user + agy
compose.yaml      # persistent evolved/ & agy_auth volumes
```

---

<sub>much love to **Pappu** — Pappu was emotion, darwin is just its cleaner public reflection.</sub>
