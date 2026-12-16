#!/usr/bin/env bash
# Fires the demo requests against the running service and prints responses.
# Usage: ./demo.sh            (all scenarios)
#        ./demo.sh traffic    (background load for the Grafana charts)
set -euo pipefail
URL="${URL:-http://localhost:8080}"

step() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$1"; }
ask()  {
  local hdr body
  hdr=$(mktemp)
  body=$(curl -s -D "$hdr" -X POST "$URL/ask" -H 'Content-Type: application/json' "$@")
  grep -iE '^(HTTP|x-request-id)' "$hdr" | tr -d '\r'
  rm -f "$hdr"
  if command -v jq >/dev/null; then echo "$body" | jq .; else echo "$body"; fi
}

if [[ "${1:-}" == "traffic" ]]; then
  echo "Sending mixed traffic for 60s (Ctrl+C to stop)..."
  end=$((SECONDS + 60))
  while (( SECONDS < end )); do
    curl -s -o /dev/null -X POST "$URL/ask" -H 'Content-Type: application/json' -d '{"question":"Where is order 1001?"}' &
    curl -s -o /dev/null -X POST "$URL/ask" -H 'Content-Type: application/json' -d '{"question":"hello"}' &
    (( RANDOM % 4 == 0 )) && curl -s -o /dev/null -X POST "$URL/ask" -H 'Content-Type: application/json' -d '{"question":""}' &
    (( RANDOM % 5 == 0 )) && curl -s -o /dev/null -X POST "$URL/ask" -H 'Content-Type: application/json' -d '{"question":"hi","simulate_failure":"persistent"}' &
    wait; sleep 0.5
  done
  exit 0
fi

step "Health";                                   curl -s "$URL/health"; echo
step "1. SUCCESS: order lookup";                 ask -d '{"question":"Where is order 1001?"}'
step "2. SUCCESS: business action (ticket)";     ask -d '{"question":"My keyboard arrived broken, I need a refund"}'
step "3. FAILURE: empty question -> 422";        ask -d '{"question":"   "}'
step "4. RETRY: transient LLM error, 2nd try ok"; ask -H 'X-Request-ID: demo-retry-001' -d '{"question":"hello","simulate_failure":"transient"}'
step "5. FALLBACK: LLM down, retries exhausted"; ask -H 'X-Request-ID: demo-fallback-001' -d '{"question":"Where is order 1002?","simulate_failure":"persistent"}'
step "6. FATAL: bad key -> no retry, fallback";  ask -d '{"question":"hello","simulate_failure":"fatal"}'
step "Tickets created";                          curl -s "$URL/tickets"; echo
step "Key metrics";                              curl -s "$URL/metrics" | grep -E '^(llm_|app_errors|business_actions)' | grep -vE '_bucket|_created'
printf '\nTrace one request in logs:  docker compose logs api | grep demo-fallback-001\n'
