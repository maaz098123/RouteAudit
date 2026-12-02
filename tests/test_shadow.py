"""
Shadow sampling (scripts/shadow.py) and the report's QUALITY section.

The planted quality regression (problem doc 2.4) sends arithmetic questions through the REAL
proxy to a fake router that answers a known share of them wrong, then runs the REAL shadow
sampling against a fake reference (always right) and checks that the report finds the planted
gap, and stays quiet on a clean router. No network; temp database.

Run it:   python -m pytest tests
"""

import json
import random
import re
import sqlite3

import httpx
import pytest
import shadow
from report import shadow_quality

from proxy import db

ROUTED, REFERENCE, JUDGE = "cheap/model", "reference/model", "judge/model"
ENDPOINT = ("http://providers.test/v1", "test-key")


# --- Fakes ----------------------------------------------------------------------------------------

def ok(content, model, cost=0.0):
    return {"model": model, "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "cost": cost}}


def true_sum(text):
    a, b = re.search(r"What is (\d+) \+ (\d+)\?", text).groups()
    return str(int(a) + int(b))


def planted_router(monkeypatch, wrong_rate, seed=7):
    """The router behind the proxy: answers sums, wrong (off by one) at a planted rate."""
    rng = random.Random(seed)
    ledger = {"wrong": 0, "calls": 0}

    async def post(self, url, json=None, **kwargs):
        ledger["calls"] += 1
        answer = true_sum(json["messages"][-1]["content"])
        if rng.random() < wrong_rate:
            ledger["wrong"] += 1
            answer = str(int(answer) + 1)
        return httpx.Response(200, json=ok(answer, ROUTED, cost=0.001), request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return ledger


class Providers:
    """Fake reference + judge providers, called directly by shadow.py (never via the proxy)."""

    def __init__(self, judge="truthful", fail=False, cost=0.0):
        self.judge, self.fail, self.cost, self.calls = judge, fail, cost, []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(json["model"])
        request = httpx.Request("POST", url)
        if self.fail:
            return httpx.Response(503, text="provider down", request=request)
        prompt = json["messages"][-1]["content"]
        if json["model"] == REFERENCE:
            return httpx.Response(200, json=ok(true_sum(prompt), REFERENCE, self.cost), request=request)
        if self.judge == "always_a":  # a judge with pure position bias
            return httpx.Response(200, json=ok("A", JUDGE), request=request)
        a, b = re.search(r"Answer A:\n(.*?)\n\nAnswer B:\n(.*?)\n\nWhich", prompt, re.S).groups()
        truth = true_sum(prompt)
        pick = "SAME" if (a == truth) == (b == truth) else ("A" if a == truth else "B")
        return httpx.Response(200, json=ok(pick, JUDGE), request=request)


def ask_sums(client, n, seed=1, headers=None):
    rng = random.Random(seed)
    for _ in range(n):
        question = f"What is {rng.randint(10, 99)} + {rng.randint(10, 99)}? Reply with the number only."
        r = client.post("/v1/chat/completions", headers={"x-task-type": "arithmetic", **(headers or {})},
                        json={"model": "auto", "messages": [{"role": "user", "content": question}]})
        assert r.status_code == 200


def run_shadow(providers, **kwargs):
    return shadow.run(providers, REFERENCE, JUDGE, ENDPOINT, ENDPOINT, **{"rate": 1.0, "max_replays": 10_000, **kwargs})


def quality():
    with sqlite3.connect(db.DB_PATH) as conn:
        return shadow_quality(conn)


# --- Planted quality regression -----------------------------------------------------------------

def test_planted_quality_regression_is_detected(client, monkeypatch):
    ledger = planted_router(monkeypatch, wrong_rate=0.2)
    ask_sums(client, 200)
    run_shadow(Providers())

    [group] = quality()["groups"]
    truth = 1 - ledger["wrong"] / ledger["calls"]
    print(f"\nplanted: {ledger['wrong']} of {ledger['calls']} wrong -> measured as-good "
          f"{group['as_good_rate']:.1%} (95% CI {group['low']:.1%} to {group['high']:.1%})")
    assert (group["task_type"], group["model"], group["decided"]) == ("arithmetic", ROUTED, 200)
    assert group["as_good_rate"] == pytest.approx(truth)       # every planted error found, nothing extra
    assert group["low"] <= 0.8 <= group["high"]                # the interval covers the planted rate
    assert group["high"] < 0.9                                 # and clearly flags a regression


def test_clean_router_stays_quiet(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    ask_sums(client, 200)
    run_shadow(Providers())
    [group] = quality()["groups"]
    assert group["as_good_rate"] == 1.0 and group["worse"] == 0
    assert group["low"] > 0.95


def test_position_biased_judge_gives_uncertain_not_a_verdict(client, monkeypatch):
    ledger = planted_router(monkeypatch, wrong_rate=0.2)
    ask_sums(client, 100)
    run_shadow(Providers(judge="always_a"))
    [group] = quality()["groups"]
    assert group["worse"] == 0                                 # the bias can't invent "worse" ...
    assert group["uncertain"] == ledger["wrong"]               # ... it shows up as uncertain
    assert group["decided"] == ledger["calls"] - ledger["wrong"]  # exact matches still count


def test_too_little_data_is_unknown(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    ask_sums(client, 20)
    run_shadow(Providers())
    [group] = quality()["groups"]
    assert not group["enough_data"]                            # 20 of 20 is not enough to call it safe
    assert group["safety"] == "unknown"


# --- Safe-to-route-cheap (feature 5) ------------------------------------------------------------

@pytest.mark.parametrize("wrong_rate, expected", [(0.0, "safe"), (0.2, "risky")])
def test_safe_to_route_call(client, monkeypatch, wrong_rate, expected):
    planted_router(monkeypatch, wrong_rate=wrong_rate)
    ask_sums(client, 200)
    run_shadow(Providers())
    assert quality()["groups"][0]["safety"] == expected


def test_uncertain_verdicts_cannot_make_a_model_look_safe(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.2)
    ask_sums(client, 200)
    run_shadow(Providers(judge="always_a"))  # every wrong answer becomes "uncertain"
    [group] = quality()["groups"]
    assert group["as_good_rate"] == 1.0     # among decided verdicts it looks perfect ...
    assert group["safety"] == "unknown"     # ... but it is not called safe


def test_safety_rule_edges():
    from report import safe_to_route
    assert safe_to_route(200, 200, 0, True, 0.05) == "safe"
    assert safe_to_route(196, 200, 0, True, 0.05) == "unknown"   # 98%, but the CI dips below 95%
    assert safe_to_route(150, 200, 0, True, 0.05) == "risky"
    assert safe_to_route(30, 30, 0, False, 0.05) == "unknown"    # not enough data
    assert safe_to_route(150, 200, 0, True, 0.30) == "unknown"   # 75%, but the CI (68.6%..) dips below 70%
    assert safe_to_route(150, 200, 0, True, 0.35) == "safe"      # a looser bar (65%) chosen in advance


# --- Architecture guardrails --------------------------------------------------------------------

def test_shadow_run_never_changes_the_calls_table(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.2)
    ask_sums(client, 30)
    with sqlite3.connect(db.DB_PATH) as conn:
        before = conn.execute("SELECT * FROM calls ORDER BY id").fetchall()
    providers = Providers()
    run_shadow(providers)
    with sqlite3.connect(db.DB_PATH) as conn:
        assert conn.execute("SELECT * FROM calls ORDER BY id").fetchall() == before
    assert providers.calls  # replays went to the providers directly, and none were logged as calls


def test_runs_are_idempotent_and_failed_replays_are_retried(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    ask_sums(client, 10)
    assert run_shadow(Providers(fail=True))["failed"] == 10
    working = Providers()
    assert run_shadow(working)["scored"] == 10                # failed ones retried
    again = Providers()
    assert run_shadow(again)["scored"] == 0 and again.calls == []  # nothing paid for twice


def test_daily_limit_stops_the_run_and_retries_later(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    ask_sums(client, 10)

    class OutOfQuota(Providers):
        def post(self, url, json=None, headers=None, timeout=None):
            self.calls.append(json["model"])
            return httpx.Response(429, text='{"error":{"message":"Rate limit exceeded: free-models-per-day"}}',
                                  request=httpx.Request("POST", url))

    out = OutOfQuota()
    summary = run_shadow(out)
    assert summary["failed"] == 1 and "daily" in summary["stopped"] and len(out.calls) == 1  # stopped at once
    assert run_shadow(Providers())["scored"] == 10              # next day: everything done, nothing lost


def test_budget_caps_stop_the_run(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    ask_sums(client, 10)
    summary = run_shadow(Providers(cost=0.01), max_usd=0.03)
    assert summary["scored"] == 3 and "max-usd" in summary["stopped"]
    summary = run_shadow(Providers(), max_replays=2)
    assert summary["scored"] == 2 and "--max 2" in summary["stopped"]


def test_unsafe_calls_are_excluded_and_counted(client, monkeypatch):
    planted_router(monkeypatch, wrong_rate=0.0)
    q = "What is 12 + 30? Reply with the number only."
    send = lambda body, headers=None: client.post("/v1/chat/completions", json=body, headers=headers or {})  # noqa: E731
    send({"model": "auto", "messages": [{"role": "user", "content": q}],
          "tools": [{"type": "function", "function": {"name": "refund"}}]})
    send({"model": "auto", "messages": [{"role": "user", "content": q}]}, {"x-routeaudit-replay": "deny"})
    send({"model": "auto", "messages": [{"role": "user", "content": q + " Mail me at sam@example.com"}]})
    send({"model": "auto", "messages": [{"role": "user", "content": q + " Card 4111 1111 1111 1111"}]})

    async def failing(self, url, **kwargs):
        return httpx.Response(500, json={"error": {"message": "boom"}}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx.AsyncClient, "post", failing)
    send({"model": "auto", "messages": [{"role": "user", "content": q}]})

    providers = Providers()
    summary = run_shadow(providers)
    assert summary == {"scored": 0, "excluded": 5, "failed": 0, "spent_usd": 0.0, "stopped": None}
    assert providers.calls == []                               # nothing unsafe was sent anywhere
    assert quality()["coverage"]["excluded"] == {"tools": 1, "app_denied": 1, "sensitive": 2, "not_answered": 1}


# --- Building blocks ------------------------------------------------------------------------------

def test_sampling_is_fixed_per_call_and_nested():
    small = {i for i in range(20_000) if shadow.in_sample(i, 0.05)}
    large = {i for i in range(20_000) if shadow.in_sample(i, 0.10)}
    assert small <= large                                      # raising the rate keeps the old sample
    assert 0.04 < len(small) / 20_000 < 0.06
    assert small == {i for i in range(20_000) if shadow.in_sample(i, 0.05)}


def test_answer_text_reads_json_and_streams():
    assert shadow.answer_text(json.dumps(ok("42", ROUTED))) == "42"
    stream = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': p}}]})}\n\n" for p in ("4", "2"))
    assert shadow.answer_text(": comment\n\n" + stream + "data: [DONE]\n\n") == "42"
    tool_call = {"choices": [{"message": {"content": None, "tool_calls": [{}]}}]}
    assert shadow.answer_text(json.dumps(tool_call)) is None


def test_json_check_decides_before_the_judge():
    body = {"messages": [{"role": "user", "content": "x"}], "response_format": {"type": "json_object"}}
    never = lambda prompt: pytest.fail("the judge must not be asked")  # noqa: E731
    assert shadow.score(body, "{not json", '{"a": 1}', never) == ("json_valid", "worse", 0.0)
    assert shadow.score(body, "Paris.", "paris", never) == ("exact_match", "as_good", 0.0)


def test_unusable_judge_reply_is_uncertain():
    body = {"messages": [{"role": "user", "content": "x"}]}
    rambling = lambda prompt: ("I think both have merits", JUDGE, 0.0)  # noqa: E731
    assert shadow.score(body, "one", "two", rambling)[1] == "uncertain"
