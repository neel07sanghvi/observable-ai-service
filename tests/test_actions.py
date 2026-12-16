import pytest

from app.actions import detect_intent, run_action


@pytest.mark.parametrize(
    "question, intent",
    [
        ("Where is order 1001?", "order_lookup"),
        ("Can you check order #1002", "order_lookup"),
        ("order number 1003 status", "order_lookup"),
        ("My headphones arrived broken", "create_ticket"),
        ("I have an issue with my account", "create_ticket"),
        ("Problems with checkout", "create_ticket"),
        ("My order 1001 arrived broken", "create_ticket"),
        ("What can you help me with?", "general"),
        # regressions found by scripts/verify.py: substring matching opened tickets
        ("Did my tissue box order 1003 arrive?", "order_lookup"),
        ("Where is order 1001? No issues, just curious", "order_lookup"),
        ("Not a problem, where is order 1002", "order_lookup"),
        ("I am without any complaints, thanks", "general"),
    ],
)
def test_detect_intent(question, intent):
    assert detect_intent(question) == intent


def test_ticket_links_order_id_and_priority():
    ctx = run_action("URGENT: order 1002 arrived damaged", "rid-1")
    assert ctx["ticket"]["order_id"] == "1002"
    assert ctx["ticket"]["priority"] == "high"
    assert ctx["ticket"]["request_id"] == "rid-1"
