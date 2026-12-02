"""
Planted-regression tests (problem doc 2.4): can RouteAudit catch a router we made worse
on purpose, by a known amount, and does it stay quiet on a clean router?

Each test drives a realistic workload (multi-turn tasks, retries, outcomes) through the REAL
proxy into tests/planted_router.py, then runs the REAL report functions on the logged data
and compares them with the fake router's own ledger (ground truth).

The planted QUALITY regression (worse answers) lives in tests/test_shadow.py, and the planted
delayed-signal gap in tests/test_signals.py.

Run it:   python -m pytest tests
"""

import json
import sqlite3

import httpx
import pytest
import report
from planted_router import CACHED_PRICE, MODEL_A, MODEL_B, PRICE, PlantedRouter

from proxy import db

SYSTEM_PROMPT = "You are the support assistant for a small bookshop. Be brief. " * 40
TASKS, TURNS, MAX_ATTEMPTS = 20, 4, 3
FAIL_RATE = 0.15  # planted: 15% of calls fail at random


@pytest.fixture(autouse=True)
def fixed_prices(monkeypatch):
    """The report's cost estimate uses the planted router's prices, not a live lookup."""
    price = {"prompt": PRICE, "completion": PRICE, "cache_read": CACHED_PRICE}
    monkeypatch.setattr(report, "get_price", lambda model: price)


def connect(monkeypatch, router):
    async def post(self, url, json=None, **kwargs):
        response = router.answer(json)
        response.request = httpx.Request("POST", url)
        return response
    monkeypatch.setattr(httpx.AsyncClient, "post", post)


def run_workload(client, timestamp_in_system_prompt=False):
    """An app doing TASKS multi-turn tasks, retrying a task (fresh conversation) when a call fails."""
    truth = {"attempts": 0, "success": 0, "failed": 0}
    for t in range(TASKS):
        task_id = f"task-{t}"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            truth["attempts"] += 1
            headers = {"x-task-id": task_id, "x-attempt": str(attempt), "x-session-id": f"{task_id}-a{attempt}"}
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            ok = True
            for turn in range(1, TURNS + 1):
                if timestamp_in_system_prompt:  # a classic app-side cache killer: unique on every call
                    stamp = f"Time: day {t}, attempt {attempt}, second {turn}. "
                    messages[0] = {"role": "system", "content": stamp + SYSTEM_PROMPT}
                messages.append({"role": "user", "content": f"Question {turn} about order {t}?"})
                r = client.post("/v1/chat/completions", json={"model": "auto", "messages": messages}, headers=headers)
                if r.status_code != 200:
                    ok = False
                    break
                messages.append(r.json()["choices"][0]["message"])
            if ok:
                break
        outcome = "success" if ok else "failed"
        truth[outcome] += 1
        assert client.post(f"/routeaudit/tasks/{task_id}/outcome", json={"outcome": outcome}).status_code == 200
    return truth


def fresh_db(monkeypatch, name):
    """Log the next workload to its own temp database, so two runs can be compared."""
    monkeypatch.setattr(db, "DB_PATH", f"{db.DB_PATH}.{name}")
    db.init_db()


def total_cached():
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute("SELECT SUM(cached_tokens) FROM calls").fetchone()[0]


def audit():
    conn = sqlite3.connect(db.DB_PATH)
    breaks = [b for session in report.session_cache_breaks(conn).values() for b in session]
    return breaks, report.task_costs(conn)


# --- Clean router: RouteAudit must stay quiet ------------------------------------------------

def test_clean_router_reports_nothing(client, monkeypatch):
    router = PlantedRouter()
    connect(monkeypatch, router)
    truth = run_workload(client)
    breaks, costs = audit()

    assert breaks == []
    assert costs["attempts"] == truth["attempts"] == TASKS        # no retries
    assert costs["failure_rate"] == 0
    assert costs["terminal_spend"] == pytest.approx(router.charged)
    assert costs["cost_per_attempt"] == pytest.approx(costs["cost_per_successful_task"])


# --- Planted cache regression: router switches model mid-conversation -------------------------

def test_planted_model_switch_is_detected(client, monkeypatch):
    router = PlantedRouter(switch_at_turn=3)
    connect(monkeypatch, router)
    run_workload(client)
    breaks, _ = audit()

    assert router.switches == TASKS
    assert len(breaks) == router.switches                         # every planted switch found, nothing extra
    assert all(b[:3] + b[5:] == (3, MODEL_A, MODEL_B, "model switch") for b in breaks)

    detected_lost = sum(b[3] for b in breaks)
    assert detected_lost > 0
    # The rule estimates the loss from the previous turn's cached count, so it is a LOWER bound:
    # the old model would also have cached the previous turn's new messages.
    assert detected_lost <= router.true_tokens_lost
    assert sum(b[4] for b in breaks) == pytest.approx(detected_lost * (PRICE - CACHED_PRICE))


def test_cache_break_estimate_is_lower_bound_by_known_margin(client, monkeypatch):
    """Pins down how much the estimate under-counts, so a change to the rule is noticed."""
    router = PlantedRouter(switch_at_turn=3)
    connect(monkeypatch, router)
    run_workload(client)
    breaks, _ = audit()
    detected_lost = sum(b[3] for b in breaks)
    print(f"\ncache loss: detected {detected_lost} tokens, true {router.true_tokens_lost} tokens "
          f"({detected_lost / router.true_tokens_lost:.0%} of the real loss)")
    assert 0.5 < detected_lost / router.true_tokens_lost <= 1


# --- Planted reliability regression: router fails calls, app retries --------------------------

def test_planted_failures_raise_cost_per_successful_task(client, monkeypatch):
    clean = PlantedRouter()
    connect(monkeypatch, clean)
    run_workload(client)
    _, clean_costs = audit()

    fresh_db(monkeypatch, "faulty")
    faulty = PlantedRouter(fail_rate=FAIL_RATE)
    connect(monkeypatch, faulty)
    truth = run_workload(client)
    _, costs = audit()

    # RouteAudit's numbers match what really happened
    assert faulty.failures_on_first_call > 0 and faulty.failures > faulty.failures_on_first_call  # both cases covered
    assert costs["attempts"] == truth["attempts"] > TASKS
    assert costs["counts"]["success"] == truth["success"]
    assert costs["counts"]["failed"] == truth["failed"]
    assert costs["terminal_spend"] == pytest.approx(faulty.charged)  # wasted partial attempts included

    # ... and the regression shows up by exactly the amount the planted failures cost
    expected = (faulty.charged / truth["success"]) / (clean.charged / TASKS)
    actual = costs["cost_per_successful_task"] / clean_costs["cost_per_successful_task"]
    assert actual == pytest.approx(expected)
    assert actual > 1.1
    print(f"\nplanted failures: {truth['attempts']} attempts for {TASKS} tasks, "
          f"cost per successful task x{actual:.2f}")


def test_failed_calls_are_logged_not_dropped(client, monkeypatch):
    router = PlantedRouter(fail_rate=FAIL_RATE)
    connect(monkeypatch, router)
    run_workload(client)
    with sqlite3.connect(db.DB_PATH) as conn:
        logged, failed = conn.execute("SELECT COUNT(*), SUM(status_code = 500) FROM calls").fetchone()
    assert logged == router.calls
    assert failed == router.failures > 0


# --- Planted app-side cache regression: a timestamp in the system prompt -----------------------

def test_timestamp_in_system_prompt_is_detected(client, monkeypatch):
    connect(monkeypatch, PlantedRouter())
    run_workload(client)
    clean_cached = total_cached()

    fresh_db(monkeypatch, "timestamp")
    connect(monkeypatch, PlantedRouter())
    run_workload(client, timestamp_in_system_prompt=True)
    breaks, _ = audit()

    assert total_cached() < clean_cached / 2               # the planted defect really did wreck the cache
    assert len(breaks) == TASKS * (TURNS - 1)               # every turn after the first, nothing extra
    assert {b[5] for b in breaks} == {"system prompt changed"}
    assert {b[1] for b in breaks} == {b[2] for b in breaks} == {MODEL_A}  # no model switch involved


@pytest.mark.parametrize("prev, cur, expected", [
    ({"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q1"}]},
     {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q1"},
                   {"role": "assistant", "content": "a1"}, {"role": "user", "content": "q2"}]}, None),
    ({"messages": [{"role": "system", "content": "s 12:00"}]},
     {"messages": [{"role": "system", "content": "s 12:01"}, {"role": "user", "content": "q"}]}, "system prompt changed"),
    ({"messages": [{"role": "user", "content": "q1"}, {"role": "user", "content": "q2"}]},
     {"messages": [{"role": "user", "content": "q1"}, {"role": "user", "content": "edited"}]}, "message 2 changed"),
    ({"tools": [{"name": "a"}, {"name": "b"}], "messages": []},
     {"tools": [{"name": "b"}, {"name": "a"}], "messages": []}, "tool list changed"),
    ({"messages": [{"role": "user", "content": "q1"}, {"role": "user", "content": "q2"}]},
     {"messages": [{"role": "user", "content": "q1"}]}, "earlier messages removed"),
])
def test_prompt_change_kinds(prev, cur, expected):
    assert report.prompt_change(json.dumps(prev), json.dumps(cur)) == expected
