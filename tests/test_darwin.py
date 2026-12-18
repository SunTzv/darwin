from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

import cogs.core as core_mod
import cogs.evolve as evolve_mod
from cogs_lint import lint_cog_code
from darwin_agy import parse_agy_stream
from sandbox_worker import process_job


# ---- 1. Allowlist AST lint ----

VALID_COG = """
from discord.ext import commands
import random

class Dice(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="roll")
    async def roll(self, ctx):
        await ctx.reply(str(random.randint(1, 6)))

async def setup(bot):
    await bot.add_cog(Dice(bot))
"""


def test_lint_accepts_minimal_valid_cog():
    assert lint_cog_code(VALID_COG) == (True, "")


@pytest.mark.parametrize(
    "snippet",
    [
        "import os\nasync def setup(bot): os.environ.get('DISCORD_TOKEN')",
        "import os as o\nasync def setup(bot): o.system('id')",
        "from os import system\nasync def setup(bot): system('id')",
        "async def setup(bot): getattr(bot, 'http')",
        "async def setup(bot): setattr(bot, 'x', 1)",
        "async def setup(bot): delattr(bot, 'x')",
        "import importlib\nasync def setup(bot): importlib.import_module('subprocess')",
        "import asyncio\nasync def setup(bot): await asyncio.create_subprocess_shell('id')",
        "import asyncio\nasync def setup(bot): await asyncio.create_subprocess_exec('id')",
        "from asyncio import create_subprocess_shell\nasync def setup(bot): await create_subprocess_shell('id')",
        "import asyncio as a\nasync def setup(bot): await a.create_subprocess_exec('id')",
        "async def setup(bot): open('.env').read()",
        "import shutil\nasync def setup(bot): shutil.rmtree('/')",
        "import socket\nasync def setup(bot): socket.socket()",
        "from random import *\nasync def setup(bot): pass",
        "async def setup(bot): eval('1+1')",
        "async def setup(bot): exec('x=1')",
        "async def setup(bot): compile('1', 'a', 'eval')",
        "async def setup(bot): __import__('os')",
        "async def setup(bot): globals()",
        "async def setup(bot): locals()",
        "async def setup(bot): vars(bot)",
        "async def setup(bot): bot.__dict__",
        "x = 1",  # missing setup(bot)
        "def broken(:",  # syntax error
    ],
)
def test_lint_rejects_disallowed_patterns(snippet: str):
    ok, reason = lint_cog_code(snippet)
    assert not ok, f"Expected rejection for: {snippet}"
    assert reason


# ---- 2. _sanitize_name / _resolve_evolved_target ----

def test_sanitize_and_resolve_evolved_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(evolve_mod, "EVOLVED_DIR", tmp_path)
    cog_file = tmp_path / "CoinFlip.py"
    cog_file.write_text("# test", encoding="utf-8")

    assert evolve_mod._sanitize_name("evolved.coinflip.py") == "coinflip"
    assert evolve_mod._sanitize_name("../bot") is None
    assert evolve_mod._sanitize_name("foo/bar") is None
    assert evolve_mod._sanitize_name("foo\\bar") is None
    assert evolve_mod._sanitize_name("_private") is None

    stem, path = evolve_mod._resolve_evolved_target("coinflip")
    assert stem == "CoinFlip"
    assert path == cog_file.resolve()

    assert evolve_mod._resolve_evolved_target("../bot") is None
    assert evolve_mod._resolve_evolved_target("evolved/../../etc/passwd") is None
    assert evolve_mod._resolve_evolved_target("_secret") is None

    # Extension loaded even if file deleted
    stem2, _ = evolve_mod._resolve_evolved_target("ghost", {"evolved.Ghost"})
    assert stem2 == "Ghost"


# ---- 3. parse_agy_stream ----

def test_parse_agy_stream_success_and_error():
    ok, text, err = parse_agy_stream(
        [
            "not json noise",
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "hi "}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "there"}}),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "done"}}),
        ]
    )
    assert (ok, text, err) == (True, "done", None)

    ok, text, err = parse_agy_stream(
        [json.dumps({"event": "result", "result": {"status": "ERROR", "error": "boom"}})]
    )
    assert (ok, err) == (False, "boom")


# ---- 4. Fence-aware split_message ----

def test_split_message_balances_fences():
    body = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(120)) + "\n```"
    chunks = core_mod.split_message(body, limit=200)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    # Every chunk should have an even number of triple-backtick lines
    for c in chunks:
        fence_lines = [ln for ln in c.splitlines() if ln.lstrip().startswith("```")]
        assert len(fence_lines) % 2 == 0, f"Unbalanced fence in chunk:\n{c}"
    # Continuation chunks should reopen with the python language tag
    assert chunks[1].startswith("```python\n")


# ---- 5. Repo integrity guard ----

def test_repo_integrity_guard_reverts_and_deletes(tmp_path: Path):
    (tmp_path / "evolved").mkdir()
    (tmp_path / "cogs").mkdir()
    bot_py = tmp_path / "bot.py"
    bot_py.write_text("# original bot\n", encoding="utf-8")
    cog_py = tmp_path / "cogs" / "core.py"
    cog_py.write_text("# original core\n", encoding="utf-8")
    config_py = tmp_path / "config.py"
    config_py.write_text("# original config\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=fake\n", encoding="utf-8")

    snap = evolve_mod.snapshot_repo_integrity(tmp_path)

    # Simulate naughty agent edits
    bot_py.write_text("# hacked\n", encoding="utf-8")
    config_py.write_text("# hacked config\n", encoding="utf-8")
    cog_py.unlink()
    sneaky = tmp_path / "evil.py"
    sneaky.write_text("# sneaky\n", encoding="utf-8")
    legit = tmp_path / "evolved" / "nice.py"
    legit.write_text("# allowed\n", encoding="utf-8")

    actions = evolve_mod.enforce_repo_integrity(tmp_path, *snap)
    assert bot_py.read_text(encoding="utf-8") == "# original bot\n"
    assert config_py.read_text(encoding="utf-8") == "# original config\n"
    assert cog_py.read_text(encoding="utf-8") == "# original core\n"
    assert not sneaky.exists()
    assert legit.exists()
    assert any("reverted modified" in a and "bot.py" in a for a in actions)
    assert any("restored deleted" in a and "core.py" in a for a in actions)
    assert any("deleted unauthorized" in a and "evil.py" in a for a in actions)


# ---- 6. Sandbox job-file protocol with fake instant agy ----

def test_sandbox_job_protocol_fast(tmp_path: Path):
    jobs_dir = tmp_path / "jobs"
    work_dir = tmp_path / "work"
    jobs_dir.mkdir()
    (work_dir / "evolved").mkdir(parents=True)

    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "from pathlib import Path\n"
        "Path('evolved/hello_test.py').write_text('async def setup(bot): pass\\n', encoding='utf-8')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'created hello_test.py'}}))\n",
        encoding="utf-8",
    )
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)

    async def run():
        submit_task = asyncio.create_task(
            evolve_mod._run_agy_sandbox(
                "make hello_test",
                jobs_dir=jobs_dir,
                timeout_seconds=2.0,
                poll_interval=0.02,
            )
        )
        # Wait briefly for job file to appear
        job_file = None
        for _ in range(50):
            found = list(jobs_dir.glob("*.job.json"))
            if found:
                job_file = found[0]
                break
            await asyncio.sleep(0.01)
        assert job_file is not None, "job file was never written"

        await process_job(job_file, jobs_dir=jobs_dir, work_dir=work_dir, agy_bin=str(fake_agy))
        return await submit_task

    ok, final_text, err = asyncio.run(run())
    assert ok is True
    assert err is None
    assert "hello_test.py" in final_text
    assert (work_dir / "evolved" / "hello_test.py").is_file()
    assert not list(jobs_dir.glob("*.job.json"))
    assert not list(jobs_dir.glob("*.result.json"))
