"""FastAPI app: /ask, /health, /metrics, /tickets.

Observability is wired in one middleware so every route gets it for free:
request ID (correlation), structured access log, latency histogram, status
counter and in-flight gauge.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator

from app.actions import TICKETS, run_action
from app.config import load_settings
from app.llm import LLMService
from app.logging_setup import request_id_var, setup_logging
from app.metrics import ERRORS, HTTP_IN_FLIGHT, HTTP_LATENCY, HTTP_REQUESTS

log = logging.getLogger("app.api")

# Accept a caller-supplied request ID only if it looks sane (prevents log injection).
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_QUIET_PATHS = {"/metrics", "/health"}  # scraped constantly; log at DEBUG to keep logs readable


# --------------------------------------------------------------------------- schemas


class AskRequest(BaseModel):
    question: str = Field(..., max_length=2000, examples=["Where is order 1001?"])
    simulate_failure: Optional[Literal["transient", "persistent", "fatal"]] = Field(
        None, description="Demo only: inject an LLM failure to exercise retry/fallback."
    )

    @field_validator("question")
    @classmethod
    def not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("question must not be empty")
        return v


class LLMInfo(BaseModel):
    provider: str
    attempts: int
    fallback: bool
    fallback_reason: Optional[str]
    latency_ms: float


class AskResponse(BaseModel):
    request_id: str
    answer: str
    action: dict
    llm: LLMInfo


# --------------------------------------------------------------------------- app


def create_app() -> FastAPI:
    settings = load_settings()
    setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.llm = LLMService(settings)
        app.state.started_at = time.time()
        log.info("service_started", extra={"llm_mode": app.state.llm.mode, "model": settings.gemini_model})
        yield
        log.info("service_stopped")

    app = FastAPI(title="Observable AI Support Service", version="1.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def observability(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex[:16]
        token = request_id_var.set(request_id)
        HTTP_IN_FLIGHT.inc()
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        except Exception:
            ERRORS.labels("internal").inc()
            log.exception("unhandled_exception", extra={"path": request.url.path})
            response = JSONResponse(
                {"error": "internal_error", "request_id": request_id}, status_code=500
            )
        finally:
            elapsed = time.perf_counter() - start
            # Use the route *template* (e.g. /ask), not the raw URL, to keep metric cardinality bounded.
            route = request.scope.get("route")
            route_label = route.path if route else "unmatched"
            HTTP_REQUESTS.labels(request.method, route_label, str(status)).inc()
            HTTP_LATENCY.labels(request.method, route_label).observe(elapsed)
            HTTP_IN_FLIGHT.dec()
            level = logging.DEBUG if request.url.path in _QUIET_PATHS else logging.INFO
            if status >= 500:
                level = logging.ERROR
            elif status >= 400:
                level = logging.WARNING
            log.log(
                level,
                "request_completed",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": status,
                    "latency_ms": round(elapsed * 1000, 1),
                    "client": request.client.host if request.client else None,
                },
            )
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        errors = [{"field": ".".join(map(str, e["loc"][1:])), "msg": e["msg"]} for e in exc.errors()]
        ERRORS.labels("validation").inc()
        log.warning("validation_failed", extra={"path": request.url.path, "errors": errors})
        return JSONResponse(
            {"error": "validation_error", "details": errors, "request_id": request_id_var.get()},
            status_code=422,
        )

    @app.post("/ask", response_model=AskResponse)
    async def ask(body: AskRequest, request: Request) -> AskResponse:
        request_id = request_id_var.get()
        log.info(
            "ask_received",
            extra={"question_chars": len(body.question), "simulate_failure": body.simulate_failure},
        )
        context = run_action(body.question, request_id)
        result = await request.app.state.llm.answer(body.question, context, body.simulate_failure)
        if result.fallback and result.fallback_reason != "no_api_key":
            ERRORS.labels("llm_degraded").inc()
        log.info(
            "ask_answered",
            extra={
                "action": context["action"],
                "provider": result.provider,
                "attempts": result.attempts,
                "fallback": result.fallback,
                "fallback_reason": result.fallback_reason,
                "llm_total_ms": result.latency_ms,
            },
        )
        return AskResponse(
            request_id=request_id,
            answer=result.text,
            action=context,
            llm=LLMInfo(
                provider=result.provider,
                attempts=result.attempts,
                fallback=result.fallback,
                fallback_reason=result.fallback_reason,
                latency_ms=result.latency_ms,
            ),
        )

    @app.get("/health")
    async def health(request: Request):
        return {
            "status": "ok",
            "llm_mode": request.app.state.llm.mode,
            "uptime_s": round(time.time() - request.app.state.started_at, 1),
        }

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/tickets")
    async def tickets():
        return {"count": len(TICKETS), "tickets": TICKETS}

    return app


app = create_app()
