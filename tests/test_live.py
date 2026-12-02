"""
Real-world checks: the REAL proxy against the REAL router in .env (OpenRouter by default).

They answer "does RouteAudit work on a live gateway, not just on our fake one?":
real usage fields, real error responses, real caching, and the report on real data.

Skipped unless ROUTEAUDIT_LIVE=1. Uses the free models from proxy/mini_router.py, sends only
dummy prompts, and logs to a temp database (routeaudit.db is untouched). Free models can be
rate-limited or taken offline; those cases SKIP with the router's message instead of failing.

PowerShell:
    $env:ROUTEAUDIT_LIVE = "1"; python -m pytest tests/test_live.py -v -s; Remove-Item Env:ROUTEAUDIT_LIVE
"""

import json
import os
import sqlite3
import uuid

import pytest
import report
from dotenv import dotenv_values

from proxy import db, main
from proxy.mini_router import AUTO_MODEL_NAME, CHEAP_MODEL

pytestmark = pytest.mark.skipif(os.getenv("ROUTEAUDIT_LIVE") != "1", reason="live test: set ROUTEAUDIT_LIVE=1")

ENV_FILE = os.path.join(os.path.dirname(__file__), "..", ".env")


@pytest.fixture
def live(client, monkeypatch):
    key = dotenv_values(ENV_FILE).get("ROUTER_API_KEY")
    if not key:
        pytest.skip("no ROUTER_API_KEY in .env")
    monkeypatch.setattr(main, "ROUTER_API_KEY", key)  # conftest gave the app a dummy key
    return client


def send(live, model, messages, headers=None):
    r = live.post("/v1/chat/completions", json={"model": model, "messages": messages}, headers=headers or {})
    if r.status_code == 429:
        pytest.skip(f"router rate-limited us: {r.text[:200]}")
    if r.status_code == 404 and model != "routeaudit/does-not-exist":
        pytest.skip(f"model unavailable on the router right now: {r.text[:200]}")
    return r


def rows(columns):
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute(f"SELECT {columns} FROM calls ORDER BY id").fetchall()


def test_live_call_is_logged_with_real_usage(live):
    r = send(live, CHEAP_MODEL, [{"role": "user", "content": "Say hello in exactly five words."}])
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"]  # the app gets the real answer back

    [(model_used, status, prompt, completion, duration, body)] = rows(
        "model_used, status_code, prompt_tokens, completion_tokens, duration_ms, response_body")
    print(f"\nlive call: model {model_used}, prompt {prompt}, completion {completion}, {duration} ms")
    assert status == 200
    assert model_used                    # the router reported which model answered
    assert prompt > 0 and completion > 0  # real usage fields were parsed
    assert duration > 0
    assert json.loads(body) == r.json()  # logged exactly what the app received


def test_live_router_error_is_passed_through_and_logged(live):
    r = send(live, "routeaudit/does-not-exist", [{"role": "user", "content": "hi"}])
    assert 400 <= r.status_code < 500, r.text
    [(status, error)] = rows("status_code, error_message")
    print(f"\nlive error: {status} {error}")
    assert status == r.status_code       # the router's real status, not a proxy crash
    assert error                         # and its real error message


def test_live_real_router_reports_which_model_answered(live):
    """openrouter/free is a real router: RouteAudit must log the model it chose, never the alias."""
    r = send(live, "openrouter/free", [{"role": "user", "content": "Reply with the word ok."}])
    assert r.status_code == 200, r.text
    [(requested, used)] = rows("requested_model, model_used")
    print(f"\nreal router: asked for {requested}, answered by {used}")
    assert requested == "openrouter/free"
    assert used == r.json()["model"] and used != "openrouter/free"


STREAM_BODY = {"model": CHEAP_MODEL, "stream": True,
               "messages": [{"role": "user", "content": "Count from 1 to 10, one number per line."}]}


def test_live_streaming_app_still_gets_its_answer(live):
    r = live.post("/v1/chat/completions", json=STREAM_BODY)
    if r.status_code in (404, 429):
        pytest.skip(f"router: {r.text[:200]}")
    assert r.status_code == 200
    assert r.text.count("data:") > 1  # the app receives the stream chunks


def test_live_streaming_is_audited(live):
    r = live.post("/v1/chat/completions", json=STREAM_BODY)
    if r.status_code in (404, 429):
        pytest.skip(f"router: {r.text[:200]}")
    assert r.status_code == 200
    [(model_used, prompt, completion, cost, error)] = rows(
        "model_used, prompt_tokens, completion_tokens, cost_usd, error_message")
    print(f"\nlive stream: model {model_used}, prompt {prompt}, completion {completion}, cost {cost}")
    assert model_used and prompt and completion and error is None  # OpenRouter sends usage in the last chunk


def test_live_shadow_sampling_end_to_end(live):
    """Real calls through the proxy, then real replays on a reference model and a real judge."""
    import httpx
    import shadow
    from report import shadow_quality

    from proxy.mini_router import STRONG_MODEL

    questions = ["What is 17 + 25? Reply with the number only.",
                 "What is the capital of Japan? Reply with one word.",
                 "Write one sentence about why the sky looks blue."]
    for q in questions:
        r = send(live, CHEAP_MODEL, [{"role": "user", "content": q}], {"x-task-type": "live-check"})
        assert r.status_code == 200, r.text
    endpoint = (main.ROUTER_BASE_URL, main.ROUTER_API_KEY)
    with httpx.Client() as http:
        summary = shadow.run(http, STRONG_MODEL, STRONG_MODEL, endpoint, endpoint, rate=1.0)
    print(f"\nlive shadow run: {summary}")
    with sqlite3.connect(db.DB_PATH) as conn:
        for row in conn.execute("SELECT call_id, status, scorer, verdict, reason FROM shadow_results"):
            print(f"  {row}")
        quality = shadow_quality(conn)
        calls_after = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    if summary["scored"] == 0:
        pytest.skip(f"no replay succeeded (free models are rate-limited or busy): {summary}")
    assert summary["scored"] + summary["failed"] == 3
    assert calls_after == 3                                   # replays were not logged as app calls
    assert quality["groups"][0]["task_type"] == "live-check"


def test_live_timestamp_in_system_prompt_is_flagged(live):
    """Same model every turn, but the system prompt starts with a changing time (problem doc 1.4d)."""
    policy = "Store policy: orders ship within two business days and returns are accepted within 30 days. " * 60
    session = f"live-ts-{uuid.uuid4().hex[:8]}"
    messages = []
    for turn, question in enumerate(["When does my order ship?", "Can I return it?", "Thanks!"], 1):
        system = {"role": "system", "content": f"Current time: 12:00:0{turn}. " + policy}
        messages = [system] + messages[1:] + [{"role": "user", "content": question}]
        r = send(live, CHEAP_MODEL, messages, {"x-session-id": session})
        assert r.status_code == 200, r.text
        messages.append({"role": "assistant", "content": r.json()["choices"][0]["message"]["content"]})

    for row in rows("model_used, prompt_tokens, cached_tokens"):
        print(f"\n  {row}", end="")
    breaks = report.session_cache_breaks(sqlite3.connect(db.DB_PATH))[session]
    print(f"\n  breaks: {[(b[0], b[3], b[5]) for b in breaks]}")
    assert [(b[0], b[5]) for b in breaks] == [(2, "system prompt changed"), (3, "system prompt changed")]


def test_live_multi_turn_routing_cache_and_report(live):
    """The README's experiment, end to end: mini router, real caching, real report on real data."""
    system = ("You are a helpful assistant for a small online bookshop. Answer in one sentence. "
              + "Store policy: orders ship within two business days, returns are accepted within "
                "thirty days with a receipt, and gift wrapping is free on request. " * 60)
    questions = ["How long does shipping take?", "Can I return a book after three weeks?",
                 "Is gift wrapping extra?", "Summarise the three policies in one line."]
    task_id = f"live-{uuid.uuid4().hex[:8]}"
    headers = {"x-session-id": task_id, "x-task-id": task_id, "x-attempt": "1"}
    messages = [{"role": "system", "content": system}]
    for question in questions:
        messages.append({"role": "user", "content": question})
        r = send(live, AUTO_MODEL_NAME, messages, headers)
        assert r.status_code == 200, r.text
        messages.append({"role": "assistant", "content": r.json()["choices"][0]["message"]["content"]})
    assert live.post(f"/routeaudit/tasks/{task_id}/outcome", json={"outcome": "success"}).status_code == 200

    turns = rows("model_used, cached_tokens, prompt_tokens, cost_usd")
    for i, (model, cached, prompt, cost) in enumerate(turns, 1):
        print(f"\n  turn {i}: {model} | prompt {prompt} | cached {cached} | ${cost}")
    assert len(turns) == 4
    assert turns[2][0] != turns[3][0], "mini router should switch model on the 'Summarise' turn"

    conn = sqlite3.connect(db.DB_PATH)
    breaks = report.session_cache_breaks(conn)[task_id]
    cached_before, cached_after = (turns[2][1] or 0), (turns[3][1] or 0)
    if cached_before == 0:
        print("  provider reported no cached tokens before the switch, so there was no cache to break")
    assert len(breaks) == (1 if cached_after < cached_before else 0)  # detector agrees with real data
    print(f"  cache breaks detected: {breaks}")

    costs = report.task_costs(conn)
    assert costs["counts"]["success"] == 1 and costs["attempts"] == 1 and costs["untracked_calls"] == 0
    print(f"  cost per successful task: ${costs['cost_per_successful_task']}")
