"""
A fake OpenAI-compatible router with defects planted on purpose (problem doc 2.4).

It behaves like a real gateway in the ways RouteAudit measures:
  - reports the model it used, token usage, cached tokens and cost on every call
  - prompt caching per model: a request reuses the longest message prefix that the SAME
    model has already seen, so switching model throws the cache away
It also keeps its own ledger (what it really charged, what caching it really lost), which the
tests use as ground truth to check RouteAudit's numbers against.

Planted defects (all off = a clean router):
  switch_at_turn  answer with a different model from this conversation turn on -> cache break
  fail_rate       this share of calls returns a 500 error, at random (seeded, so runs repeat)
                  -> the app has to retry the task. Random, not "every n-th call": a fixed
                  period locks onto the same turn of every attempt and hides cases.
"""

import json
import random

import httpx

MODEL_A = "planted/model-a"
MODEL_B = "planted/model-b"
PRICE = 1e-6          # USD per prompt / completion token, same for both models
CACHED_PRICE = 1e-7   # USD per cached prompt token
COMPLETION_TOKENS = 5


def tokens(message) -> int:
    return len(message.get("content") or "") // 4 + 4  # rough, like a real tokenizer plus overhead


class PlantedRouter:
    def __init__(self, switch_at_turn=None, fail_rate=0.0, seed=1):
        self.switch_at_turn = switch_at_turn
        self.fail_rate = fail_rate
        self.random = random.Random(seed)
        self.calls = 0
        self.failures = 0
        self.failures_on_first_call = 0  # an attempt that failed before doing anything useful
        self.seen = {MODEL_A: set(), MODEL_B: set()}  # model -> message prefixes it has cached
        # Ground truth ledger
        self.charged = 0.0
        self.switches = 0
        self.true_tokens_lost = 0  # what MODEL_A would have had cached, minus what MODEL_B had

    def _cached(self, model, keys) -> int:
        for k in range(len(keys), 0, -1):  # longest prefix this model has seen
            if tuple(keys[:k]) in self.seen[model]:
                return sum(self._sizes[:k])
        return 0

    def answer(self, body) -> httpx.Response:
        self.calls += 1
        messages = body["messages"]
        turn = sum(m["role"] == "user" for m in messages)
        if self.random.random() < self.fail_rate:
            self.failures += 1
            self.failures_on_first_call += turn == 1
            return httpx.Response(500, json={"error": {"message": "planted failure"}})  # failed calls aren't billed

        model = MODEL_B if self.switch_at_turn and turn >= self.switch_at_turn else MODEL_A

        keys = [json.dumps(m, sort_keys=True) for m in messages]
        self._sizes = [tokens(m) for m in messages]
        prompt_tokens = sum(self._sizes)
        cached = self._cached(model, keys)
        if model == MODEL_B and turn == self.switch_at_turn:
            self.switches += 1
            self.true_tokens_lost += self._cached(MODEL_A, keys) - cached
        for k in range(1, len(keys) + 1):
            self.seen[model].add(tuple(keys[:k]))

        cost = (prompt_tokens - cached) * PRICE + cached * CACHED_PRICE + COMPLETION_TOKENS * PRICE
        self.charged += cost
        return httpx.Response(200, json={
            "model": model,
            "choices": [{"message": {"role": "assistant", "content": f"Answer to turn {turn}."}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": COMPLETION_TOKENS,
                "prompt_tokens_details": {"cached_tokens": cached},
                "cost": cost,
            },
        })
