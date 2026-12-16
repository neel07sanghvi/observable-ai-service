"""Business actions: look up a (mock) order, or create a support ticket.

Intent detection is rule-based on purpose: it is deterministic, free and
testable, and the LLM is only used to phrase the final answer.
"""

from __future__ import annotations

import itertools
import logging
import re
from datetime import datetime, timezone

from app.metrics import BUSINESS_ACTIONS

log = logging.getLogger("app.actions")

ORDERS = {
    "1001": {"order_id": "1001", "item": "Wireless headphones", "status": "shipped", "eta": "2026-12-18"},
    "1002": {"order_id": "1002", "item": "Mechanical keyboard", "status": "processing", "eta": "2026-12-21"},
    "1003": {"order_id": "1003", "item": "USB-C hub", "status": "delivered", "eta": "2026-12-12"},
}

TICKETS: list[dict] = []
_ticket_ids = itertools.count(1001)

ORDER_RE = re.compile(r"\border\s*(?:no\.?|number|#)?\s*(\d{3,})", re.IGNORECASE)
# Whole words only (\b): plain substring matching made "tissue" and "no issues" open tickets.
TICKET_RE = re.compile(
    r"\b(tickets?|complaints?|broken|damaged|refunds?|not working|issues?|problems?)\b", re.IGNORECASE
)
# Negated phrases ("no issues", "not a problem") are removed before keyword matching.
NEGATED_RE = re.compile(
    r"\b(?:no|not\s+an?|without(?:\s+any)?|never\s+had\s+an?y?)\s+(?:issues?|problems?|complaints?)\b",
    re.IGNORECASE,
)
URGENT_RE = re.compile(r"\b(urgent|asap|immediately|refunds?)\b", re.IGNORECASE)


def detect_intent(question: str) -> str:
    if TICKET_RE.search(NEGATED_RE.sub(" ", question)):
        return "create_ticket"
    if ORDER_RE.search(question):
        return "order_lookup"
    return "general"


def run_action(question: str, request_id: str) -> dict:
    """Execute the business action for this question and return its result as context."""
    intent = detect_intent(question)

    if intent == "order_lookup":
        order_id = ORDER_RE.search(question).group(1)
        order = ORDERS.get(order_id)
        outcome = "found" if order else "not_found"
        BUSINESS_ACTIONS.labels("order_lookup", outcome).inc()
        log.info("action_order_lookup", extra={"order_id": order_id, "outcome": outcome})
        return {"action": "order_lookup", "order_id": order_id, "found": bool(order), "order": order}

    if intent == "create_ticket":
        priority = "high" if URGENT_RE.search(question) else "normal"
        order_match = ORDER_RE.search(question)
        ticket = {
            "id": f"TICKET-{next(_ticket_ids)}",
            "summary": question[:120],
            "order_id": order_match.group(1) if order_match else None,
            "priority": priority,
            "status": "open",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "request_id": request_id,  # links the ticket back to the logs of the request that made it
        }
        TICKETS.append(ticket)
        BUSINESS_ACTIONS.labels("create_ticket", "created").inc()
        log.info("action_ticket_created", extra={"ticket_id": ticket["id"], "priority": priority})
        return {"action": "create_ticket", "ticket": ticket}

    BUSINESS_ACTIONS.labels("general", "none").inc()
    return {"action": "general"}
