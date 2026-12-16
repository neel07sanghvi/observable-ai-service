"""LLM layer: Gemini provider, mock provider, and retry + fallback logic.

Flow for every request:

    primary (Gemini)  --attempt 1--> fail (retryable)?  wait 0.5s
                      --attempt 2--> fail (retryable)?  wait 1.0s
                      --attempt 3--> fail?               give up
    fallback (Mock)   --> always answers, so the user still gets a response

Non-retryable errors (bad API key, invalid request) skip straight to the
fallback: retrying them would only waste time. If no API key is configured,
the mock is used directly.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Optional, Protocol

from app.config import Settings
from app.metrics import LLM_CALLS, LLM_FALLBACKS, LLM_LATENCY, LLM_RETRIES

log = logging.getLogger("app.llm")

# HTTP status codes worth retrying: rate limit and transient server errors.
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class LLMError(Exception):
    def __init__(self, message: str, *, retryable: bool, status: Optional[int] = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class Provider(Protocol):
    name: str

    async def generate(self, question: str, context: dict) -> str: ...


# --------------------------------------------------------------------------- providers


def build_prompt(question: str, context: dict) -> str:
    lines = [
        "You are a concise customer-support assistant for an online store.",
        "Answer in 2-3 sentences. Use the action result below if present; never invent order data.",
    ]
    if context:
        lines.append(f"Action result: {context}")
    lines.append(f"Customer question: {question}")
    return "\n".join(lines)


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str):
        from google import genai  # imported lazily so mock-only runs don't need it configured

        self._client = genai.Client(api_key=api_key)
        self._model = model

    async def generate(self, question: str, context: dict) -> str:
        from google.genai import errors

        try:
            resp = await self._client.aio.models.generate_content(
                model=self._model, contents=build_prompt(question, context)
            )
        except errors.APIError as e:
            raise LLMError(
                f"Gemini API error {e.code}: {e.message}",
                retryable=e.code in RETRYABLE_STATUS,
                status=e.code,
            ) from e
        except Exception as e:  # network errors, DNS, connection resets
            raise LLMError(f"Gemini transport error: {e!r}", retryable=True) from e

        text = (resp.text or "").strip()
        if not text:
            raise LLMError("Gemini returned an empty response", retryable=True)
        return text


class MockProvider:
    """Deterministic answers built from the action result. Never fails."""

    def __init__(self, name: str = "mock"):
        self.name = name

    async def generate(self, question: str, context: dict) -> str:
        await asyncio.sleep(0.02)  # pretend to do some work
        action = context.get("action")
        if action == "create_ticket":
            t = context["ticket"]
            return (
                f"I've raised support ticket {t['id']} (priority: {t['priority']}). "
                "Our team will get back to you within 24 hours."
            )
        if action == "order_lookup":
            if context.get("found"):
                o = context["order"]
                return f"Order {o['order_id']} ({o['item']}) is currently '{o['status']}'. ETA: {o['eta']}."
            return f"I couldn't find order {context['order_id']}. Please double-check the order number."
        return (
            "Thanks for your question! I can look up orders (e.g. 'where is order 1001?') "
            "or raise a support ticket (e.g. 'my item arrived broken')."
        )


class FaultInjectingProvider:
    """Wraps a provider and fails on purpose, to demo retry and fallback.

    transient  -> fails the 1st attempt only (retry succeeds)
    persistent -> fails every attempt with a retryable 503 (fallback kicks in)
    fatal      -> fails with a non-retryable 401 (no retry, straight to fallback)
    """

    def __init__(self, inner: Provider, mode: str):
        self._inner = inner
        self._mode = mode
        self._attempts = 0
        self.name = inner.name

    async def generate(self, question: str, context: dict) -> str:
        self._attempts += 1
        if self._mode == "transient" and self._attempts == 1:
            raise LLMError("Simulated 503 Service Unavailable", retryable=True, status=503)
        if self._mode == "persistent":
            raise LLMError("Simulated 503 Service Unavailable", retryable=True, status=503)
        if self._mode == "fatal":
            raise LLMError("Simulated 401 invalid API key", retryable=False, status=401)
        return await self._inner.generate(question, context)


# --------------------------------------------------------------------------- service


@dataclass
class LLMResult:
    text: str
    provider: str
    attempts: int
    fallback: bool
    fallback_reason: Optional[str]
    latency_ms: float


class LLMService:
    def __init__(self, settings: Settings, primary: Optional[Provider] = None):
        self.settings = settings
        if primary is not None:
            self.primary: Optional[Provider] = primary
        elif settings.gemini_api_key:
            self.primary = GeminiProvider(settings.gemini_api_key, settings.gemini_model)
        else:
            self.primary = None
        self.fallback = MockProvider()

    @property
    def mode(self) -> str:
        return self.primary.name if self.primary else "mock"

    async def answer(self, question: str, context: dict, simulate_failure: Optional[str] = None) -> LLMResult:
        start = time.perf_counter()
        primary = self.primary

        if simulate_failure:
            # Without a key, inject faults into a mock "primary" so retry still demos offline.
            primary = FaultInjectingProvider(primary or MockProvider("mock-primary"), simulate_failure)

        if primary is None:
            log.info("llm_fallback", extra={"reason": "no_api_key"})
            return await self._use_fallback(question, context, "no_api_key", attempts=0, start=start)

        reason = "retries_exhausted"
        max_attempts = 1 + self.settings.llm_max_retries
        for attempt in range(1, max_attempts + 1):
            t0 = time.perf_counter()
            try:
                text = await asyncio.wait_for(
                    primary.generate(question, context), timeout=self.settings.llm_timeout_s
                )
            except asyncio.TimeoutError:
                err = LLMError(f"timed out after {self.settings.llm_timeout_s}s", retryable=True, status=408)
                outcome = "timeout"
            except LLMError as e:
                err = e
                outcome = "retryable_error" if e.retryable else "fatal_error"
            else:
                elapsed = time.perf_counter() - t0
                LLM_CALLS.labels(primary.name, "success").inc()
                LLM_LATENCY.labels(primary.name).observe(elapsed)
                log.info(
                    "llm_call_succeeded",
                    extra={"provider": primary.name, "attempt": attempt, "llm_latency_ms": round(elapsed * 1000, 1)},
                )
                return LLMResult(text, primary.name, attempt, False, None, _ms_since(start))

            elapsed = time.perf_counter() - t0
            LLM_CALLS.labels(primary.name, outcome).inc()
            LLM_LATENCY.labels(primary.name).observe(elapsed)
            log.warning(
                "llm_call_failed",
                extra={
                    "provider": primary.name,
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                    "outcome": outcome,
                    "status": err.status,
                    "error": str(err),
                    "llm_latency_ms": round(elapsed * 1000, 1),
                },
            )

            if not err.retryable:
                reason = "fatal_error"
                break
            if attempt < max_attempts:
                # Exponential backoff with jitter: 0.5s, 1s, 2s ... (+ up to 50% random),
                # so many clients retrying at once don't hit the provider in lockstep.
                delay = self.settings.llm_backoff_base_s * (2 ** (attempt - 1))
                delay += random.uniform(0, delay / 2)
                LLM_RETRIES.labels(primary.name).inc()
                log.info("llm_retry_scheduled", extra={"next_attempt": attempt + 1, "backoff_s": round(delay, 3)})
                await asyncio.sleep(delay)

        log.error("llm_fallback", extra={"reason": reason, "attempts": attempt})
        return await self._use_fallback(question, context, reason, attempts=attempt, start=start)

    async def _use_fallback(self, question, context, reason, *, attempts, start) -> LLMResult:
        LLM_FALLBACKS.labels(reason).inc()
        text = await self.fallback.generate(question, context)
        LLM_CALLS.labels(self.fallback.name, "success").inc()
        return LLMResult(text, self.fallback.name, attempts, True, reason, _ms_since(start))


def _ms_since(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)
