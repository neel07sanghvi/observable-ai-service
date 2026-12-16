"""Mixed traffic in three phases so the Grafana dashboard tells a story:

  normal    real Gemini answers + some invalid requests
  incident  simulated Gemini outage: most requests hit retries -> fallback
  recovery  back to normal

Real Gemini calls are capped (default 10/min) to respect the free tier; the
rest of the traffic (validation errors, simulated failures) never reaches Gemini.

Usage: .venv/bin/python scripts/load.py [--minutes-per-phase 1.5] [--gemini-per-min 10]
"""

from __future__ import annotations

import argparse
import asyncio
import random
import time
from collections import Counter

import httpx

GEMINI_QUESTIONS = [
    "Where is order 1001?", "What's the status of order 1002?", "Has order 1003 been delivered?",
    "Where is order 4242?", "My keyboard arrived broken", "URGENT: refund for damaged order 1002",
    "What can you help me with?",
]
TICK_S = 0.1
INVALID = [{"question": ""}, {"question": "   "}, {}, {"question": 7}]

PHASES = {
    #           (rps of non-Gemini traffic, share of it that is a simulated outage)
    "normal":   (0.05, 0.0),   # mostly real Gemini traffic + ~3 invalid requests/min
    "incident": (1.0, 0.85),   # Gemini "down": retries -> fallback for most requests
    "recovery": (0.05, 0.0),
}


async def send(client, body, stats, phase, sem):
    async with sem:
        try:
            r = await client.post("/ask", json=body)
            d = r.json()
            key = d["llm"]["provider"] + (f"/{d['llm']['fallback_reason']}" if d["llm"]["fallback"] else "") \
                if r.status_code == 200 else str(r.status_code)
        except Exception as e:  # noqa: BLE001
            key = f"client_error:{type(e).__name__}"
        stats[phase][key] += 1


async def run_phase(client, phase, seconds, gemini_per_min, stats, sem):
    rps, outage_share = PHASES[phase]
    end = time.monotonic() + seconds
    next_gemini = time.monotonic()
    tasks = []
    print(f"--> phase '{phase}' for {seconds:.0f}s", flush=True)
    while time.monotonic() < end:
        now = time.monotonic()
        if now >= next_gemini and phase != "incident":
            tasks.append(asyncio.create_task(send(client, {"question": random.choice(GEMINI_QUESTIONS)}, stats, phase, sem)))
            next_gemini = now + 60 / gemini_per_min
        if random.random() < rps * TICK_S:  # Poisson-ish arrivals at `rps`
            if random.random() < outage_share:
                mode = random.choices(["persistent", "fatal"], weights=[4, 1])[0]
                body = {"question": random.choice(GEMINI_QUESTIONS), "simulate_failure": mode}
            else:
                body = random.choice(INVALID)
            tasks.append(asyncio.create_task(send(client, body, stats, phase, sem)))
        await asyncio.sleep(TICK_S)
    await asyncio.gather(*tasks)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--minutes-per-phase", type=float, default=1.5)
    ap.add_argument("--gemini-per-min", type=float, default=10)
    args = ap.parse_args()

    stats = {p: Counter() for p in PHASES}
    sem = asyncio.Semaphore(20)
    async with httpx.AsyncClient(base_url=args.url, timeout=60) as client:
        for phase in PHASES:
            await run_phase(client, phase, args.minutes_per_phase * 60, args.gemini_per_min, stats, sem)

    print("\nResults by phase (who answered / status):")
    for phase, c in stats.items():
        print(f"  {phase:<9} total={sum(c.values()):<4} " + "  ".join(f"{k}={v}" for k, v in c.most_common()))


if __name__ == "__main__":
    asyncio.run(main())
