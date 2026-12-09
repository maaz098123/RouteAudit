"""
The ticket-triage workload (scripts/workload.py), run through the real proxy against a fake router
with planted mistakes. No network; temp database.

Run it:   python -m pytest tests
"""

import sqlite3

import httpx
import pytest
import shadow
import workload as wl

from proxy import db


def fake_router(monkeypatch, tasks, misroute_every=0, garbage_every=0, first_call_429=False, cost=0.0):
    """Answers triage correctly, except: every n-th triage answer is a WRONG category, every m-th is garbage."""
    truth = {ticket: category for _, _, ticket, category in tasks}
    state = {"triage": 0, "calls": 0}

    async def post(self, url, json=None, **kwargs):
        state["calls"] += 1
        request = httpx.Request("POST", url)
        if first_call_429 and state["calls"] == 1:
            return httpx.Response(429, json={"error": {"message": "slow down"}}, request=request)
        system, ticket = json["messages"][0]["content"], json["messages"][1]["content"]
        if system == wl.SYSTEM_REPLY:
            answer = "Sorry about that, we are on it."
        else:
            state["triage"] += 1
            answer = truth[ticket].capitalize() + "."
            if garbage_every and state["triage"] % garbage_every == 0:
                answer = "I think this is about something else entirely"
            elif misroute_every and state["triage"] % misroute_every == 0:
                answer = next(c for c in wl.CATEGORIES if c != truth[ticket])
        body = {"model": "cheap/model", "choices": [{"message": {"role": "assistant", "content": answer}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 1, "cost": cost}}
        return httpx.Response(200, json=body, request=request)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)


def rows(sql):
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute(sql).fetchall()


def test_tasks_are_repeatable_and_never_look_sensitive():
    tasks = wl.make_tasks(300)
    assert tasks == wl.make_tasks(300)
    assert {category for *_, category in tasks} == set(wl.CATEGORIES)
    assert 0.1 < sum(t[1] == "reply_draft" for t in tasks) / 300 < 0.3
    for _, _, ticket, _ in tasks:  # shadow sampling must not exclude them
        assert not shadow.EMAIL.search(ticket) and not shadow.LONG_NUMBER.search(ticket)


def test_offset_continues_the_same_ticket_sequence():
    # day 1: tickets 0..39, day 2: --offset 40 --tasks 40 -> exactly tickets 40..79, no repeats
    day1 = wl.make_tasks(0 + 40)[0:]
    day2 = wl.make_tasks(40 + 40)[40:]
    assert day1 + day2 == wl.make_tasks(80)
    assert not {t[0] for t in day1} & {t[0] for t in day2}


def test_replies_only_run_never_repeats_the_main_tickets():
    replies = wl.make_tasks(50, seed=43, reply_share=1.0)
    assert {t[1] for t in replies} == {"reply_draft"}
    assert not {t[0] for t in replies} & {t[0] for t in wl.make_tasks(500, seed=42)}
    assert wl.make_tasks(30, seed=43, reply_share=1.0)[15:] == replies[15:30]  # --offset still works


def test_app_behaviour_through_the_proxy(client, monkeypatch):
    tasks = wl.make_tasks(60)
    fake_router(monkeypatch, tasks, misroute_every=5, garbage_every=7)
    summary = wl.run(client, "", "openrouter/free", tasks)
    s = summary["by_model"]["cheap/model"]

    assert summary["tasks"] == 60 and summary["failed_tasks"] == 0
    assert s["misrouted"] > 0 and s["unparseable"] > 0
    # wrong-but-valid answers became delayed signals, one per misrouted task
    assert rows("SELECT COUNT(*) FROM task_signals WHERE signal = 'ticket_misrouted'") == [(s["misrouted"],)]
    # garbage answers were retried as attempt 2
    assert rows("SELECT COUNT(DISTINCT task_id) FROM calls WHERE attempt = 2") == [(s["unparseable"],)]
    assert rows("SELECT COUNT(*), SUM(outcome = 'success') FROM task_outcomes") == [(60, 60)]
    assert rows("SELECT COUNT(DISTINCT task_type) FROM calls") == [(2,)]


def test_rate_limit_waits_and_retries(client, monkeypatch):
    tasks = wl.make_tasks(3)
    fake_router(monkeypatch, tasks, first_call_429=True)
    waits = []
    summary = wl.run(client, "", "m", tasks, sleep=waits.append)
    assert waits == [2] and summary["failed_tasks"] == 0 and summary["calls"] == 4


def test_daily_limit_stops_without_marking_tasks_failed(client, monkeypatch):
    tasks = wl.make_tasks(10)
    fake_router(monkeypatch, tasks)
    real_post = httpx.AsyncClient.post
    state = {"calls": 0}

    async def quota_after_three(self, url, json=None, **kwargs):  # tasks 1-3 work, then the daily quota runs out
        state["calls"] += 1
        if state["calls"] > 3:
            return httpx.Response(429, json={"error": {"message": "Rate limit exceeded: free-models-per-day."}},
                                  request=httpx.Request("POST", url))
        return await real_post(self, url, json=json, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "post", quota_after_three)

    waits = []
    summary = wl.run(client, "", "m", tasks, sleep=waits.append)
    assert summary["tasks"] == 3 and "daily" in summary["stopped"]  # next --offset = 3: ticket 4 is not skipped
    assert waits == []                                              # no pointless waiting and retrying
    assert rows("SELECT COUNT(*), SUM(outcome = 'failed') FROM task_outcomes") == [(3, 0)]


def test_spend_cap_stops_the_run(client, monkeypatch):
    tasks = wl.make_tasks(20)
    fake_router(monkeypatch, tasks, cost=0.01)
    summary = wl.run(client, "", "m", tasks, max_usd=0.03)
    assert summary["tasks"] == 3 and "max-usd" in summary["stopped"]


@pytest.mark.parametrize("answer, expected", [
    ("Billing", "billing"), ("refund.", "refund"), (" Technical: crash", "technical"),
    ("I think it's billing", None), ("", None), (None, None),
])
def test_parse_category(answer, expected):
    assert wl.parse_category(answer) == expected
