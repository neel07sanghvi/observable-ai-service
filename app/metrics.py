"""Prometheus metrics. Names follow Prometheus conventions (unit suffix, _total)."""

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests by route, method and status code.",
    ["method", "route", "status"],
)

HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "End-to-end HTTP request latency.",
    ["method", "route"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)

HTTP_IN_FLIGHT = Gauge("http_requests_in_flight", "Requests currently being processed.")

ERRORS = Counter(
    "app_errors_total",
    "Application errors by type (validation, llm_error, internal, ...).",
    ["type"],
)

LLM_CALLS = Counter(
    "llm_calls_total",
    "Individual LLM call attempts by provider and outcome.",
    ["provider", "outcome"],  # outcome: success | retryable_error | fatal_error | timeout
)

LLM_LATENCY = Histogram(
    "llm_call_duration_seconds",
    "Latency of individual LLM call attempts.",
    ["provider"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20),
)

LLM_RETRIES = Counter("llm_retries_total", "Retry attempts made after a failed LLM call.", ["provider"])

LLM_FALLBACKS = Counter(
    "llm_fallbacks_total",
    "Requests answered by the mock fallback instead of the primary LLM.",
    ["reason"],  # no_api_key | retries_exhausted | fatal_error
)

BUSINESS_ACTIONS = Counter(
    "business_actions_total",
    "Business actions executed by type and outcome.",
    ["action", "outcome"],
)
