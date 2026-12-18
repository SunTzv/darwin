from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

DEFAULT_PREFIX = "!"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemma-4-31b-it"
DEFAULT_AGY_BIN = "agy"
DEFAULT_EVOLVE_TIMEOUT = 300
DEFAULT_EVOLVE_MODE = "local"
DEFAULT_JOBS_DIR = "/jobs"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_CHAT_COOLDOWN = 8.0
DEFAULT_LLM_MAX_CONCURRENCY = 3


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    discord_token: str
    command_prefix: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_fallback_model: str
    evolve_mode: str
    evolve_agy_bin: str
    evolve_timeout_seconds: int
    evolve_jobs_dir: str
    log_level: str
    chat_cooldown_seconds: float
    llm_max_concurrency: int


def load_settings() -> Settings:
    discord_token = os.environ.pop("DISCORD_TOKEN", "").strip()
    llm_api_key = os.environ.pop("LLM_API_KEY", "").strip()

    evolve_mode = (os.getenv("EVOLVE_MODE", DEFAULT_EVOLVE_MODE).strip() or DEFAULT_EVOLVE_MODE).lower()
    if evolve_mode not in {"local", "sandbox"}:
        evolve_mode = DEFAULT_EVOLVE_MODE

    return Settings(
        discord_token=discord_token,
        command_prefix=os.getenv("COMMAND_PREFIX", DEFAULT_PREFIX).strip() or DEFAULT_PREFIX,
        llm_api_key=llm_api_key,
        llm_base_url=(os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL).rstrip("/"),
        llm_model=os.getenv("LLM_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        llm_fallback_model=os.getenv("LLM_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip(),
        evolve_mode=evolve_mode,
        evolve_agy_bin=os.getenv("EVOLVE_AGY_BIN", DEFAULT_AGY_BIN).strip() or DEFAULT_AGY_BIN,
        evolve_timeout_seconds=_parse_int("EVOLVE_TIMEOUT_SECONDS", DEFAULT_EVOLVE_TIMEOUT),
        evolve_jobs_dir=os.getenv("EVOLVE_JOBS_DIR", DEFAULT_JOBS_DIR).strip() or DEFAULT_JOBS_DIR,
        log_level=(os.getenv("LOG_LEVEL", DEFAULT_LOG_LEVEL).strip() or DEFAULT_LOG_LEVEL).upper(),
        chat_cooldown_seconds=_parse_float("CHAT_COOLDOWN_SECONDS", DEFAULT_CHAT_COOLDOWN),
        llm_max_concurrency=_parse_int("LLM_MAX_CONCURRENCY", DEFAULT_LLM_MAX_CONCURRENCY),
    )


settings = load_settings()
