"""
Delayed quality signals (problem doc feature 4): the app reports, days later, what happened to a
task (ticket reopened, commit reverted). The report ties it to the model that gave the final answer.

Run it:   python -m pytest tests
"""

import random
import sqlite3

import httpx
import pytest
from report import delayed_signals

from proxy import db

CHEAP, STRONG = "cheap/model", "strong/model"


@pytest.fixture
def router(monkeypatch):
    """A router that answers with whatever model was asked for (or fails, if asked to)."""
    async def post(self, url, json=None, **kwargs):
        if json["model"] == "fail":
            return httpx.Response(500, json={"error": {"message": "boom"}}, request=httpx.Request("POST", url))
        body = {"model": json["model"], "choices": [{"message": {"role": "assistant", "content": "done"}}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)


def call(client, task_id, model, task_type="support"):
    return client.post("/v1/chat/completions", headers={"x-task-id": task_id, "x-task-type": task_type},
                       json={"model": model, "messages": [{"role": "user", "content": "help"}]})


def signal(client, task_id, name="ticket_reopened", bad=True):
    return client.post(f"/routeaudit/tasks/{task_id}/signal", json={"signal": name, "bad": bad})


def report():
    with sqlite3.connect(db.DB_PATH) as conn:
        return {g["model"]: g for g in delayed_signals(conn)["groups"]}


def run_workload(client, reopen_rate, n=200, seed=3):
    """n tasks per model; each task's ticket gets reopened later at the model's planted rate."""
    rng = random.Random(seed)
    truth = {CHEAP: 0, STRONG: 0}
    for model in (CHEAP, STRONG):
        for i in range(n):
            task_id = f"{model}-{i}"
            assert call(client, task_id, model).status_code == 200
            signal(client, task_id, "customer_replied", bad=False)  # a good sign never counts as bad
            if rng.random() < reopen_rate[model]:
                truth[model] += 1
                signal(client, task_id)
                signal(client, task_id)  # reported twice: still one task
    return truth


def test_planted_signal_gap_is_measured(client, router):
    truth = run_workload(client, {CHEAP: 0.30, STRONG: 0.10})
    groups = report()
    for model, rate in ((CHEAP, 0.30), (STRONG, 0.10)):
        g = groups[model]
        print(f"\n{model}: planted {rate:.0%}, measured {g['rate']:.1%} (95% CI {g['low']:.1%} to {g['high']:.1%})")
        assert (g["tasks"], g["bad_tasks"]) == (200, truth[model])   # exact counts
        assert g["low"] <= rate <= g["high"]                         # the interval covers the planted rate
    assert groups[CHEAP]["low"] > groups[STRONG]["high"]              # the gap is clearly visible


def test_no_false_gap_on_equal_models(client, router):
    run_workload(client, {CHEAP: 0.10, STRONG: 0.10})
    groups = report()
    assert groups[CHEAP]["low"] <= groups[STRONG]["high"] and groups[STRONG]["low"] <= groups[CHEAP]["high"]


def test_task_is_credited_to_the_model_that_gave_the_final_answer(client, router):
    call(client, "t1", CHEAP)       # first try on the cheap model ...
    call(client, "t1", STRONG)      # ... escalated: the strong model gave the final answer
    call(client, "t1", "fail")      # a later failed call doesn't count as an answer
    signal(client, "t1")
    groups = report()
    assert list(groups) == [STRONG] and groups[STRONG]["bad_tasks"] == 1


def test_signal_endpoint_validates(client, router):
    call(client, "t1", CHEAP)
    assert signal(client, "unknown-task").status_code == 404
    assert client.post("/routeaudit/tasks/t1/signal", json={"signal": ""}).status_code == 422
    assert client.post("/routeaudit/tasks/t1/signal", json={}).status_code == 422
    r = client.post("/routeaudit/tasks/t1/signal", json={"signal": "commit_reverted"})
    assert r.status_code == 200 and r.json()["bad"] is True     # bad by default


def test_task_ids_with_slashes_work_on_both_task_endpoints(client, router):
    call(client, "org/ticket-42", CHEAP)
    assert client.post("/routeaudit/tasks/org/ticket-42/outcome", json={"outcome": "success"}).status_code == 200
    assert signal(client, "org/ticket-42").status_code == 200
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT task_id FROM task_outcomes").fetchall() == [("org/ticket-42",)]
        assert conn.execute("SELECT task_id FROM task_signals").fetchall() == [("org/ticket-42",)]


def test_small_groups_are_unknown(client, router):
    for i in range(10):
        call(client, f"t{i}", CHEAP)
        signal(client, f"t{i}")
    assert not report()[CHEAP]["enough_data"]


def test_no_signals_reported_gives_none(client, router):
    call(client, "t1", CHEAP)
    with sqlite3.connect(db.DB_PATH) as conn:
        assert delayed_signals(conn) is None
