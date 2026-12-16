"""Runtime configuration, read once from environment variables."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str | None
    gemini_model: str
    llm_timeout_s: float
    llm_max_retries: int  # retries AFTER the first attempt
    llm_backoff_base_s: float
    log_level: str


def load_settings() -> Settings:
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        llm_timeout_s=float(os.getenv("LLM_TIMEOUT_S", "10")),
        llm_max_retries=int(os.getenv("LLM_MAX_RETRIES", "2")),
        llm_backoff_base_s=float(os.getenv("LLM_BACKOFF_BASE_S", "0.5")),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
    )
