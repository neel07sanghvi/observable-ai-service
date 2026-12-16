# Observable AI Support Service

A FastAPI service that answers customer questions using **Gemini** (or a mock),
performs a **business action** (order lookup / support-ticket creation), and is
fully instrumented with **structured JSON logs, request correlation IDs,
Prometheus metrics, a Grafana dashboard and alert rules**.

**Engineering improvement:** *Retry + fallback + request correlation IDs.*

## Run it

```bash
cp .env.example .env          # optional: add GEMINI_API_KEY (free at aistudio.google.com)
docker compose up -d --build
./demo.sh                     # fires all demo scenarios
./demo.sh traffic             # 60s of mixed load so Grafana charts move
.venv/bin/python scripts/verify.py   # 28 checks: actual vs expected for every request type
.venv/bin/python scripts/load.py     # ~4.5 min: normal -> Gemini outage -> recovery
```

| What | URL |
|---|---|
| API docs (Swagger) | http://localhost:8080/docs |
| Health | http://localhost:8080/health |
| Raw metrics | http://localhost:8080/metrics |
| Prometheus (+ alerts) | http://localhost:9090 (Alerts tab) |
| Grafana dashboard | http://localhost:3000 (no login) |

Logs: `docker compose logs -f api`.
Follow one request: `docker compose logs api | grep <request_id>`.

Tests (no Docker needed):

```bash
uv venv --python 3.12 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest -v
RUN_LIVE=1 GEMINI_API_KEY=... .venv/bin/python -m pytest -k live   # real Gemini call
```

## Architecture

```
client ──► FastAPI middleware ─────────────────────────────────────────────┐
           • request ID (accept X-Request-ID or generate)                  │
           • latency histogram, status counter, in-flight gauge            │
           • one JSON access log per request                               │
              │                                                            │
              ▼                                                            │
        POST /ask ──► validation (422 on bad input, counted + logged)      │
              │                                                            │
              ▼                                                            │
        actions.run_action()   rule-based intent → order_lookup | create_ticket
              │                (ticket stores request_id → links to logs)  │
              ▼                                                            │
        LLMService.answer()                                                │
           Gemini ─ try 1 ─✗─ wait 0.5s ─ try 2 ─✗─ wait 1s ─ try 3 ─✗─┐   │
              │✓                                                       ▼   │
              │                      fallback: MockProvider (always answers)
              ▼                                                            │
        JSON response { request_id, answer, action, llm{provider, attempts,│
                        fallback, fallback_reason, latency_ms} }  ◄────────┘
                                   │
   /metrics ◄── Prometheus (scrapes every 5s, evaluates alerts) ◄── Grafana
```

| File | Responsibility |
|---|---|
| `app/main.py` | Routes, schemas, observability middleware, validation handler |
| `app/llm.py` | Gemini + mock providers, retry with backoff, fallback, fault injection |
| `app/actions.py` | Intent detection, mock orders, ticket creation |
| `app/metrics.py` | All Prometheus metric definitions |
| `app/logging_setup.py` | JSON log formatter + request-ID ContextVar |
| `prometheus/alerts.yml` | HighErrorRate, LLMFallbackSpike, HighP95Latency |
| `grafana/dashboards/ai-service.json` | Auto-provisioned dashboard |

## How retry works (in plain words)

1. Call Gemini.
2. If it fails with a **temporary** error (429 rate limit, 5xx, timeout, network),
   wait and try again: 0.5s, then 1s (exponential backoff + random jitter so
   many clients don't retry at the same instant). Max 3 attempts in total.
3. If it fails with a **permanent** error (401 bad key, 400 bad request),
   don't retry, because retrying can't fix it.
4. If all attempts fail, the **mock provider answers** so the user still gets a
   useful response (HTTP 200), and `fallback_reason` says why.
5. No API key at all → mock is used directly (`fallback_reason: no_api_key`).

Every attempt is logged with the same `request_id`, and counted in
`llm_calls_total{outcome}`, `llm_retries_total` and `llm_fallbacks_total{reason}`.

### Demo switch: `simulate_failure`

Real outages are hard to trigger on demand, so `/ask` accepts an optional field:

| Value | What happens | Expected result |
|---|---|---|
| `transient` | 1st attempt fails with 503 | `attempts: 2`, no fallback |
| `persistent` | every attempt fails with 503 | `attempts: 3`, `fallback_reason: retries_exhausted` |
| `fatal` | 401 invalid key | `attempts: 1`, `fallback_reason: fatal_error` |

It works with or without an API key. In production you'd disable it.

## Metrics

| Metric | Type | Labels | Why |
|---|---|---|---|
| `http_requests_total` | counter | method, route, status | traffic + error rate |
| `http_request_duration_seconds` | histogram | method, route | p50/p95/p99 latency |
| `http_requests_in_flight` | gauge | | saturation |
| `app_errors_total` | counter | type (validation, llm_degraded, internal) | what kind of errors |
| `llm_calls_total` | counter | provider, outcome | LLM health per attempt |
| `llm_call_duration_seconds` | histogram | provider | LLM vs app latency |
| `llm_retries_total` | counter | provider | retry pressure |
| `llm_fallbacks_total` | counter | reason | degraded-mode rate |
| `business_actions_total` | counter | action, outcome | business-level KPIs |

The `route` label uses the route **template**, not the raw URL, so random URLs
can't blow up metric cardinality.

## Example log trail (one request, one ID)

```json
{"level":"INFO","request_id":"demo-fallback-001","event":"ask_received","simulate_failure":"persistent"}
{"level":"INFO","request_id":"demo-fallback-001","event":"action_order_lookup","order_id":"1002","outcome":"found"}
{"level":"WARNING","request_id":"demo-fallback-001","event":"llm_call_failed","attempt":1,"status":503}
{"level":"INFO","request_id":"demo-fallback-001","event":"llm_retry_scheduled","next_attempt":2,"backoff_s":0.61}
{"level":"WARNING","request_id":"demo-fallback-001","event":"llm_call_failed","attempt":2,"status":503}
{"level":"INFO","request_id":"demo-fallback-001","event":"llm_retry_scheduled","next_attempt":3,"backoff_s":1.12}
{"level":"WARNING","request_id":"demo-fallback-001","event":"llm_call_failed","attempt":3,"status":503}
{"level":"ERROR","request_id":"demo-fallback-001","event":"llm_fallback","reason":"retries_exhausted"}
{"level":"INFO","request_id":"demo-fallback-001","event":"request_completed","status":200,"latency_ms":1790.4}
```

## Talking points for the video

**Debugging insight (this really happened while building it).** After adding
the Gemini key, `/health` said `llm_mode: gemini`, yet every answer came back
with `"provider": "mock"`. Nothing crashed, and users still got answers, so
without observability this would have gone unnoticed. The signals:

1. Response: `fallback: true, fallback_reason: "fatal_error", attempts: 1`.
2. Metrics: `llm_calls_total{provider="gemini",outcome="fatal_error"}` rising,
   `llm_fallbacks_total{reason="fatal_error"}` rising, `LLMFallbackSpike` alert firing.
3. Logs: `docker compose logs api | grep <request_id>` →
   `llm_call_failed status=404 "models/gemini-2.5-flash is no longer available
   to new users. Please use models/gemini-3.5-flash-lite"`.

Root cause: the model was retired for new keys. Because 404 is classified as
**non-retryable**, the service didn't waste 3 attempts and backoff on it; it
fell back immediately (215 ms). Fix: `GEMINI_MODEL=gemini-3.5-flash-lite`
(configurable via env, so no code change needed in production). Lesson: a
silent fallback hides failures from users *and* from engineers, so fallbacks
must be counted and alerted on, not just logged.

**Second bug, caught by `scripts/verify.py`.** "Where is order 1001? No issues"
and "Did my tissue box order 1003 arrive?" both opened support tickets. The
response showed `action: create_ticket` where `order_lookup` was expected, and
`/tickets` had 5 tickets instead of 3. Root cause: keyword matching used
substrings, so "t-**issue**" and "no **issues**" matched "issue". Fix: whole-word
regex plus stripping negated phrases ("no issues", "not a problem"), with
regression tests in `tests/test_actions.py`. `business_actions_total{action="create_ticket"}`
is the metric that would show this in production: tickets rising faster than complaints.

**Performance analysis (measured).** Over 80 real Gemini calls
(`gemini-3.5-flash-lite`, free tier): min 0.6 s, **median 5.5 s**, p95 8.4 s,
max 9.0 s, plus **3 calls that hit the 10 s timeout**; all 3 were retried and
succeeded, so users never saw them. The app itself adds only ~25 ms (mock-path
latency). So >99% of `/ask` latency is the LLM, which is why there is a
separate `llm_call_duration_seconds` histogram: without it you can't tell
"our code is slow" from "the provider is slow".
I tested whether model "thinking" caused it (`thinking_level` minimal/low):
no thinking tokens were used and latency stayed random (0.8-9.5 s), so it is
provider-side queueing. Options: paid tier, a lower timeout + hedged request
(send a 2nd call if the 1st is slow), or caching answers for repeated questions.

**Tradeoff: retries vs latency.** Retries raise success rate but add worst-case
latency (3 attempts × timeout + backoff). I capped it at 2 retries with short
backoff and a 10s timeout, and made the fallback instant, so worst case is
bounded. Also: logging a JSON line per step costs a little CPU/IO and storage,
so `/metrics` and `/health` log at DEBUG, and the question text itself is not
logged (only its length): privacy and volume.

**What I'd add next.** OpenTelemetry traces (spans for action vs LLM time) →
Tempo/Jaeger; logs → Loki so Grafana can jump from a metric spike to the logs;
Alertmanager routing to Slack; a circuit breaker so we stop calling Gemini at
all while it's down.
