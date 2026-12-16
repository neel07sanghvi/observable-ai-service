"""API tests.

Two groups:
  * NO API KEY  -> service must transparently answer from the mock provider.
  * WITH A KEY  -> a fake "Gemini" provider is injected so we can force
                   success, transient failures, persistent failures, fatal
                   errors and timeouts without network calls or cost.
A final optional test hits the real Gemini API (RUN_LIVE=1 + GEMINI_API_KEY).
"""

import asyncio
import os

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.config import load_settings
from app.llm import LLMError, LLMService
from app.main import create_app


def metric(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


class FakeGemini:
    """Stands in for Gemini. `fail_times` failures first, then succeeds."""

    name = "gemini"

    def __init__(self, fail_times=0, retryable=True, status=503, delay=0.0):
        self.fail_times, self.retryable, self.status, self.delay = fail_times, retryable, status, delay
        self.calls = 0

    async def generate(self, question, context):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.calls <= self.fail_times:
            raise LLMError(f"fake {self.status}", retryable=self.retryable, status=self.status)
        return "Real-LLM style answer."


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("LLM_BACKOFF_BASE_S", "0.01")  # keep tests fast
    monkeypatch.setenv("LLM_TIMEOUT_S", "0.2")
    with TestClient(create_app()) as c:
        yield c


def use_fake(client, fake):
    client.app.state.llm = LLMService(load_settings(), primary=fake)
    return fake


# --------------------------------------------------------------------------- basics


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["llm_mode"] == "mock"


def test_request_id_generated_and_echoed(client):
    r = client.post("/ask", json={"question": "hello"})
    assert r.headers["X-Request-ID"] == r.json()["request_id"]

    r = client.post("/ask", json={"question": "hello"}, headers={"X-Request-ID": "trace-abc-123"})
    assert r.headers["X-Request-ID"] == "trace-abc-123"
    assert r.json()["request_id"] == "trace-abc-123"


def test_malicious_request_id_is_replaced(client):
    r = client.post("/ask", json={"question": "hi"}, headers={"X-Request-ID": "bad id\n{json}"})
    assert r.headers["X-Request-ID"] != "bad id\n{json}"


def test_metrics_endpoint_exposes_prometheus_format(client):
    client.post("/ask", json={"question": "hello"})
    body = client.get("/metrics").text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds_bucket" in body
    assert "llm_fallbacks_total" in body


# --------------------------------------------------------------------------- NO API KEY


def test_no_key_falls_back_to_mock_for_order_lookup(client):
    before = metric("llm_fallbacks_total", reason="no_api_key")
    r = client.post("/ask", json={"question": "Where is order 1001?"})
    data = r.json()
    assert r.status_code == 200
    assert data["llm"] == {**data["llm"], "provider": "mock", "fallback": True, "fallback_reason": "no_api_key"}
    assert data["action"]["action"] == "order_lookup"
    assert "shipped" in data["answer"]
    assert metric("llm_fallbacks_total", reason="no_api_key") == before + 1


def test_no_key_creates_ticket(client):
    r = client.post("/ask", json={"question": "My headphones arrived broken, need a refund"})
    data = r.json()
    ticket = data["action"]["ticket"]
    assert ticket["id"].startswith("TICKET-")
    assert ticket["priority"] == "high"
    assert ticket["request_id"] == data["request_id"]  # ticket is traceable to logs
    assert ticket["id"] in data["answer"]
    assert any(t["id"] == ticket["id"] for t in client.get("/tickets").json()["tickets"])


def test_unknown_order(client):
    data = client.post("/ask", json={"question": "where is order 9999"}).json()
    assert data["action"]["found"] is False
    assert "couldn't find" in data["answer"]


# --------------------------------------------------------------------------- invalid input


@pytest.mark.parametrize(
    "payload",
    [{"question": ""}, {"question": "   "}, {}, {"question": 123}, {"question": "x" * 2001}],
)
def test_invalid_input_returns_422_with_request_id(client, payload):
    before = metric("app_errors_total", type="validation")
    r = client.post("/ask", json=payload)
    assert r.status_code == 422
    assert r.json()["error"] == "validation_error"
    assert r.json()["request_id"] == r.headers["X-Request-ID"]
    assert metric("app_errors_total", type="validation") == before + 1


# --------------------------------------------------------------------------- WITH API KEY (fake Gemini)


def test_with_key_success_first_try(client):
    fake = use_fake(client, FakeGemini())
    data = client.post("/ask", json={"question": "hello"}).json()
    assert data["llm"]["provider"] == "gemini"
    assert data["llm"]["attempts"] == 1
    assert data["llm"]["fallback"] is False
    assert fake.calls == 1


def test_with_key_transient_error_is_retried_then_succeeds(client):
    before = metric("llm_retries_total", provider="gemini")
    fake = use_fake(client, FakeGemini(fail_times=1))
    data = client.post("/ask", json={"question": "hello"}).json()
    assert data["llm"]["provider"] == "gemini"
    assert data["llm"]["attempts"] == 2
    assert data["llm"]["fallback"] is False
    assert fake.calls == 2
    assert metric("llm_retries_total", provider="gemini") == before + 1


def test_with_key_persistent_error_exhausts_retries_then_falls_back(client):
    before = metric("llm_fallbacks_total", reason="retries_exhausted")
    fake = use_fake(client, FakeGemini(fail_times=99))
    r = client.post("/ask", json={"question": "Where is order 1002?"})
    data = r.json()
    assert r.status_code == 200  # user still gets an answer
    assert data["llm"]["provider"] == "mock"
    assert data["llm"]["fallback_reason"] == "retries_exhausted"
    assert data["llm"]["attempts"] == 3  # 1 try + 2 retries
    assert fake.calls == 3
    assert "processing" in data["answer"]
    assert metric("llm_fallbacks_total", reason="retries_exhausted") == before + 1


def test_with_key_fatal_error_is_not_retried(client):
    fake = use_fake(client, FakeGemini(fail_times=99, retryable=False, status=401))
    data = client.post("/ask", json={"question": "hello"}).json()
    assert fake.calls == 1  # no pointless retries on a bad key
    assert data["llm"]["fallback_reason"] == "fatal_error"


def test_with_key_timeout_is_retried(client):
    before = metric("llm_calls_total", provider="gemini", outcome="timeout")
    use_fake(client, FakeGemini(delay=1.0))  # longer than LLM_TIMEOUT_S=0.2
    data = client.post("/ask", json={"question": "hello"}).json()
    assert data["llm"]["fallback_reason"] == "retries_exhausted"
    assert metric("llm_calls_total", provider="gemini", outcome="timeout") == before + 3


# --------------------------------------------------------------------------- simulate_failure (demo switch)


@pytest.mark.parametrize(
    "mode, attempts, fallback_reason",
    [("transient", 2, None), ("persistent", 3, "retries_exhausted"), ("fatal", 1, "fatal_error")],
)
def test_simulate_failure_modes_without_key(client, mode, attempts, fallback_reason):
    data = client.post("/ask", json={"question": "hello", "simulate_failure": mode}).json()
    assert data["llm"]["attempts"] == attempts
    assert data["llm"]["fallback_reason"] == fallback_reason


# --------------------------------------------------------------------------- live Gemini (optional)


@pytest.mark.skipif(
    not (os.getenv("RUN_LIVE") and os.getenv("GEMINI_API_KEY")),
    reason="set RUN_LIVE=1 and GEMINI_API_KEY to call the real Gemini API",
)
def test_live_gemini(monkeypatch):
    with TestClient(create_app()) as c:
        data = c.post("/ask", json={"question": "Where is order 1001?"}).json()
        assert data["llm"]["provider"] == "gemini", data
        assert data["llm"]["fallback"] is False
