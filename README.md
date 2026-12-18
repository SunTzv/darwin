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

---

## Layout

```text
bot.py            # entry point + safe extension loading
cogs/core.py      # ping, chat, @mention listener, LLM helper
cogs/evolve.py    # owner-only evolve (via agy) & evolve undo
evolved/          # where generated cogs live (gitignored, safe-loaded on boot)
```

---

<sub>much love to **Pappu** — Pappu was emotion, darwin is just its cleaner public reflection.</sub>
