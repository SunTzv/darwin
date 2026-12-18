from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from darwin_agy import DEFAULT_TIMEOUT_SECONDS, run_agy_subprocess

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("sandbox_worker")

DEFAULT_JOBS_DIR = Path(os.getenv("EVOLVE_JOBS_DIR", "/jobs"))
DEFAULT_WORK_DIR = Path(os.getenv("EVOLVE_WORK_DIR", "/work"))
HEARTBEAT_NAME = ".worker.heartbeat"
HEARTBEAT_INTERVAL = 5.0


def _parse_poll_interval() -> float:
    raw = os.getenv("SANDBOX_POLL_INTERVAL", "0.5").strip()
    try:
        val = float(raw)
        return val if val > 0 else 0.5
    except ValueError:
        return 0.5


POLL_INTERVAL = _parse_poll_interval()


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)


def _touch_heartbeat(jobs_dir: Path) -> None:
    hb = jobs_dir / HEARTBEAT_NAME
    tmp = hb.with_suffix(".tmp")
    tmp.write_text(str(time.time()), encoding="utf-8")
    tmp.replace(hb)


async def _heartbeat_loop(jobs_dir: Path, stop_event: asyncio.Event, interval: float = HEARTBEAT_INTERVAL) -> None:
    while not stop_event.is_set():
        try:
            _touch_heartbeat(jobs_dir)
        except OSError as exc:
            logger.warning("Failed to update heartbeat: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            pass


async def process_job(
    job_path: Path,
    *,
    jobs_dir: Path,
    work_dir: Path,
    agy_bin: str | None = None,
) -> Path:
    job_id = job_path.name[: -len(".job.json")]
    result_path = jobs_dir / f"{job_id}.result.json"
    try:
        data = json.loads(job_path.read_text(encoding="utf-8"))
        prompt = str(data.get("prompt", ""))
        timeout = max(1, int(float(data.get("timeout", DEFAULT_TIMEOUT_SECONDS))))
    except (OSError, ValueError, TypeError) as exc:
        logger.error("Invalid job file %s: %s", job_path.name, exc)
        _write_json_atomic(result_path, {"ok": False, "final_text": "", "error": f"Invalid job payload: {exc}"})
        job_path.unlink(missing_ok=True)
        return result_path

    logger.info("Running job %s (timeout=%ss)", job_id, timeout)
    ok, final_text, error = await run_agy_subprocess(
        prompt,
        cwd=work_dir,
        timeout_seconds=timeout,
        agy_bin=agy_bin,
    )
    _write_json_atomic(result_path, {"ok": ok, "final_text": final_text, "error": error})
    job_path.unlink(missing_ok=True)
    logger.info("Finished job %s (ok=%s)", job_id, ok)
    return result_path


async def worker_loop(
    jobs_dir: Path = DEFAULT_JOBS_DIR,
    work_dir: Path = DEFAULT_WORK_DIR,
    poll_interval: float = POLL_INTERVAL,
    once: bool = False,
) -> None:
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "evolved").mkdir(parents=True, exist_ok=True)
    logger.info("Sandbox worker watching %s (cwd=%s)", jobs_dir, work_dir)

    stop_event = asyncio.Event()
    hb_task = asyncio.create_task(_heartbeat_loop(jobs_dir, stop_event))
    try:
        while True:
            for job_path in sorted(jobs_dir.glob("*.job.json")):
                await process_job(job_path, jobs_dir=jobs_dir, work_dir=work_dir)
            if once:
                return
            await asyncio.sleep(poll_interval)
    finally:
        stop_event.set()
        await hb_task


if __name__ == "__main__":
    asyncio.run(worker_loop())
