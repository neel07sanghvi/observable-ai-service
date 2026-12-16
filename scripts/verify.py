"""Send every kind of request to the running service and compare actual vs expected.

Usage:  .venv/bin/python scripts/verify.py [--url http://localhost:8080] [--gap 4]

`--gap` is the pause (seconds) after each request that reaches real Gemini,
to stay under the free-tier rate limit.
"""

from __future__ import annotations

import argparse
import sys
import time

import httpx

GREEN, RED, YELLOW, DIM, END = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"

# Each scenario: name, request, and expected fields. "calls_gemini" marks
# requests that reach the real LLM (they get a pause afterwards).
SCENARIOS = [
    # ---------------------------------------------------------------- order lookups
    dict(name="Order 1001 (shipped)", body={"question": "Where is order 1001?"}, calls_gemini=True,
         expect=dict(status=200, action="order_lookup", found=True, provider="gemini", attempts=1,
                     fallback=False, answer_has=["ship"])),
    dict(name="Order 1002 (processing)", body={"question": "What's the status of order 1002?"}, calls_gemini=True,
         expect=dict(status=200, action="order_lookup", found=True, provider="gemini", answer_has=["process"])),
    dict(name="Order 1003 (delivered)", body={"question": "order number 1003 - has it arrived?"}, calls_gemini=True,
         expect=dict(status=200, action="order_lookup", found=True, provider="gemini", answer_has=["deliver"])),
    dict(name="Order with # sign", body={"question": "Can you check order #1002 for me"}, calls_gemini=True,
         expect=dict(status=200, action="order_lookup", order_id="1002", found=True)),
    dict(name="Unknown order 9999", body={"question": "Where is order 9999?"}, calls_gemini=True,
         expect=dict(status=200, action="order_lookup", found=False, provider="gemini", answer_has=["9999"])),
    # ---------------------------------------------------------------- tickets (business action)
    dict(name="Ticket: broken item", body={"question": "My headphones arrived broken"}, calls_gemini=True,
         expect=dict(status=200, action="create_ticket", priority="normal", provider="gemini", answer_has=["TICKET-"])),
    dict(name="Ticket: urgent refund", body={"question": "URGENT: I need a refund for my damaged keyboard"},
         calls_gemini=True, expect=dict(status=200, action="create_ticket", priority="high")),
    dict(name="Ticket wins over lookup", body={"question": "My order 1001 arrived broken"}, calls_gemini=True,
         expect=dict(status=200, action="create_ticket")),
    # ---------------------------------------------------------------- general / tricky wording
    dict(name="General question", body={"question": "What can you help me with?"}, calls_gemini=True,
         expect=dict(status=200, action="general", provider="gemini", fallback=False)),
    dict(name="'no issues' is not a ticket", body={"question": "Where is order 1001? No issues, just curious"},
         calls_gemini=True, expect=dict(status=200, action="order_lookup")),
    dict(name="'tissue' is not a ticket", body={"question": "Did my tissue box order 1003 arrive?"},
         calls_gemini=True, expect=dict(status=200, action="order_lookup", order_id="1003")),
    # ---------------------------------------------------------------- invalid input
    dict(name="Empty question", body={"question": ""}, expect=dict(status=422, error="validation_error")),
    dict(name="Whitespace question", body={"question": "    "}, expect=dict(status=422, error="validation_error")),
    dict(name="Missing field", body={}, expect=dict(status=422, error="validation_error")),
    dict(name="Wrong type (number)", body={"question": 42}, expect=dict(status=422, error="validation_error")),
    dict(name="Too long (2001 chars)", body={"question": "x" * 2001}, expect=dict(status=422, error="validation_error")),
    dict(name="Bad simulate_failure value", body={"question": "hi", "simulate_failure": "boom"},
         expect=dict(status=422, error="validation_error")),
    dict(name="Malformed JSON", raw='{"question": "hi"', expect=dict(status=422, error="validation_error")),
    # ---------------------------------------------------------------- retry & fallback
    dict(name="Transient failure -> retry ok", body={"question": "Where is order 1001?", "simulate_failure": "transient"},
         calls_gemini=True, expect=dict(status=200, provider="gemini", attempts=2, fallback=False)),
    dict(name="Persistent failure -> fallback", body={"question": "Where is order 1002?", "simulate_failure": "persistent"},
         expect=dict(status=200, provider="mock", attempts=3, fallback=True, fallback_reason="retries_exhausted",
                     answer_has=["processing"])),
    dict(name="Fatal error -> no retry", body={"question": "hi", "simulate_failure": "fatal"},
         expect=dict(status=200, provider="mock", attempts=1, fallback=True, fallback_reason="fatal_error")),
    # ---------------------------------------------------------------- correlation IDs
    dict(name="Custom request ID echoed", body={"question": "hi", "simulate_failure": "fatal"},
         headers={"X-Request-ID": "verify-trace-001"}, expect=dict(status=200, request_id="verify-trace-001")),
    dict(name="Unsafe request ID replaced", body={"question": "hi", "simulate_failure": "fatal"},
         headers={"X-Request-ID": "evil id\" injected"}, expect=dict(status=200, request_id_not="evil id\" injected")),
]


def actual_fields(resp: httpx.Response) -> dict:
    data = resp.json()
    out = {"status": resp.status_code, "request_id": data.get("request_id"), "error": data.get("error")}
    if resp.status_code == 200:
        action = data["action"]
        out.update(
            action=action.get("action"),
            found=action.get("found"),
            order_id=action.get("order_id"),
            priority=(action.get("ticket") or {}).get("priority"),
            answer=data["answer"],
            **{k: data["llm"][k] for k in ("provider", "attempts", "fallback", "fallback_reason")},
        )
    out["header_request_id"] = resp.headers.get("x-request-id")
    return out


def compare(expect: dict, got: dict) -> list[str]:
    problems = []
    for key, want in expect.items():
        if key == "answer_has":
            ans = (got.get("answer") or "").lower()
            problems += [f"answer missing '{w}'" for w in want if w.lower() not in ans]
        elif key == "request_id_not":
            if got.get("request_id") == want:
                problems.append("unsafe request ID was accepted")
        elif got.get(key) != want:
            problems.append(f"{key}: expected {want!r}, got {got.get(key)!r}")
    if got.get("request_id") != got.get("header_request_id"):
        problems.append("body request_id != X-Request-ID header")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--gap", type=float, default=4.0)
    args = ap.parse_args()

    client = httpx.Client(base_url=args.url, timeout=60)
    tickets_before = client.get("/tickets").json()["count"]
    passed = failed = 0
    llm_problems = 0

    for i, sc in enumerate(SCENARIOS, 1):
        headers = {"Content-Type": "application/json", **sc.get("headers", {})}
        t0 = time.perf_counter()
        if "raw" in sc:
            resp = client.post("/ask", content=sc["raw"], headers=headers)
        else:
            resp = client.post("/ask", json=sc["body"], headers=headers)
        ms = (time.perf_counter() - t0) * 1000
        got = actual_fields(resp)
        problems = compare(sc["expect"], got)

        # A Gemini outage/rate-limit is the service working as designed, not a code bug: flag it separately.
        degraded = sc.get("calls_gemini") and got.get("fallback") and sc["expect"].get("provider") != "mock"
        if degraded:
            llm_problems += 1

        ok = not problems
        passed += ok
        failed += not ok
        mark = f"{GREEN}PASS{END}" if ok else f"{RED}FAIL{END}"
        summary = f"status={got['status']}"
        if got["status"] == 200:
            summary += (f" action={got['action']} provider={got['provider']} attempts={got['attempts']}"
                        f" fallback={got['fallback_reason'] or '-'}")
        print(f"{i:>2}. {mark} {sc['name']:<32} {summary}  {DIM}{ms:.0f}ms id={got['request_id']}{END}")
        if got.get("answer"):
            print(f"      {DIM}answer: {got['answer'][:150]}{END}")
        for p in problems:
            print(f"      {RED}- {p}{END}")
        if degraded:
            print(f"      {YELLOW}! Gemini call fell back ({got['fallback_reason']}): check logs for id {got['request_id']}{END}")
        if sc.get("calls_gemini"):
            time.sleep(args.gap)

    # Non-/ask checks
    extra = []
    tickets_after = client.get("/tickets").json()["count"]
    extra.append(("3 tickets created", tickets_after - tickets_before == 3, f"created {tickets_after - tickets_before}"))
    h = client.get("/health").json()
    extra.append(("/health ok + gemini mode", h["status"] == "ok" and h["llm_mode"] == "gemini", str(h)))
    r = client.get("/does-not-exist")
    extra.append(("Unknown route -> 404 with request ID", r.status_code == 404 and "x-request-id" in r.headers,
                  f"status={r.status_code}"))
    m = client.get("/metrics").text
    extra.append(("Metrics exposed", all(k in m for k in ("http_requests_total", "llm_calls_total",
                                                          "llm_fallbacks_total", "business_actions_total")), ""))
    extra.append(("404 uses 'unmatched' route label", 'route="unmatched"' in m, ""))
    for name, ok, detail in extra:
        passed += ok
        failed += not ok
        print(f"    {GREEN + 'PASS' + END if ok else RED + 'FAIL' + END} {name:<32} {DIM}{detail}{END}")

    print(f"\n{passed} passed, {failed} failed" + (f", {llm_problems} Gemini fallbacks" if llm_problems else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
