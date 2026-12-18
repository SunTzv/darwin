from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
from pathlib import Path

DEFAULT_AGY_BIN = "agy"
DEFAULT_TIMEOUT_SECONDS = 300
AUTH_ERROR_MARKERS = (
    "login",
    "sign in",
    "unauthenticated",
    "not authenticated",
    "credential",
    "oauth",
    "401",
)

OAUTH_INSTRUCTIONS = (
    "Complete Antigravity OAuth setup once:\n"
    "1. Docker: `docker compose exec sandbox agy login` (or `agy login` locally).\n"
    "2. Open the printed URL in your browser and sign in with Google.\n"
    "3. Re-run `evolve <prompt>`."
)


def scrubbed_env() -> dict[str, str]:
    """Minimal env for agy so bot secrets are never passed into the subprocess."""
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


def configured_agy_bin(raw: str | None = None) -> str:
    value = (raw if raw is not None else os.getenv("EVOLVE_AGY_BIN", DEFAULT_AGY_BIN)).strip()
    return os.path.expanduser(value or DEFAULT_AGY_BIN)


def find_agy_bin(agy_bin: str, env: dict[str, str]) -> str | None:
    if os.path.sep in agy_bin or (os.path.altsep and os.path.altsep in agy_bin):
        return agy_bin if os.path.isfile(agy_bin) and os.access(agy_bin, os.X_OK) else None
    return shutil.which(agy_bin, path=env.get("PATH"))


def looks_like_auth_error(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in AUTH_ERROR_MARKERS)


def parse_agy_stream(lines: list[str]) -> tuple[bool, str, str | None]:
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


async def terminate_process_group(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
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


async def run_agy_subprocess(
    prompt_text: str,
    *,
    cwd: Path,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    agy_bin: str | None = None,
) -> tuple[bool, str, str | None]:
    """Run Antigravity (agy) non-interactively in a scrubbed env with process-group timeout."""
    env = scrubbed_env()
    exe = configured_agy_bin(agy_bin)
    resolved = find_agy_bin(exe, env)

    if resolved is None:
        return False, "", f"`{exe}` not found."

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
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        return False, "", f"`{exe}` not found."
    except OSError as exc:
        return False, "", f"Failed to start `{exe}`: {exc}"

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds + 10)
    except asyncio.CancelledError:
        await terminate_process_group(proc)
        raise
    except TimeoutError:
        await terminate_process_group(proc)
        return False, "", f"`agy` timed out after {timeout_seconds}s."

    stdout_lines = stdout_b.decode("utf-8", errors="replace").splitlines()
    stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
    status_ok, final_text, error_msg = parse_agy_stream(stdout_lines)

    if proc.returncode != 0 or not status_ok:
        detail = error_msg or stderr_text[:400] or f"exit code {proc.returncode}"
        msg = f"`agy` failed: {detail}"
        if looks_like_auth_error(f"{detail}\n{stderr_text}"):
            msg += f"\n\n{OAUTH_INSTRUCTIONS}"
        return False, final_text, msg

    return True, final_text, None
