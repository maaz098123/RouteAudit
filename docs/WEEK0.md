# Week 0: does an existing tool already do this?

The problem doc says RouteAudit only continues past a small first version if existing tools can't already answer these questions. Try **one** tool hands-on, with the same kind of traffic, and fill in the boxes. Write what you *saw*, not what the docs promise.

**Tool tried:** ☐ Langfuse ☑ Arize Phoenix ☐ other: ________
**Version / cloud or self-hosted:** Phoenix 22.3.0, self-hosted (local, `phoenix serve`) **Date:** 11 Dec 2026

**Setup:** send the ticket-triage workload (`scripts/workload.py`) through the tool, so both tools see the same traffic. Use the tool's own way of capturing calls (its SDK, its OpenAI integration, or its proxy/gateway if it has one).

Verdict for each question: **Built in**, **Possible with setup** (say how much work), or **Not possible**.

---

**What was actually run:** `scripts/week0_phoenix_trace.py`, about 10 traced calls through OpenRouter's free `nvidia/nemotron-3.5-lightning:free` (the default `liquid/lfm-3-1.7b:free` was busy): one task with a retry, and the same 3-turn chat with and without a changing timestamp in the system prompt.

---

> **Corrected 24 Dec 2026.** The first version said Phoenix couldn't show cached tokens and needed paid provider keys. That was wrong. It came from about 10 calls with a model that reported 0 cached tokens, and from not finding a setting. The verdicts below were revised after reading the code of the installed version (22.3.0). Features marked *(from the code)* were found there and **not tried hands-on**.

## 1. Cost per task, with retries and failures included

- Verdict: **Partly built in**
- Phoenix has cost and token totals per session *(from the code)*, so calls that share a session ID can be totalled. No cost per *successful* task was found.

## 2. Which change broke the prompt cache, and what it cost

- Verdict: **Partly built in**
- Phoenix records cached-token counts *(from the code)*. In the trial they were all 0 because the model reported 0, so the trial couldn't test this. No feature that names the *cause* of a drop was found.

## 3. Quality gap against a reference model, with uncertainty

- Verdict: **Possible with setup**
- Phoenix has a playground, datasets, experiments and evaluators, and supports custom providers with their own base URL *(from the code)*, so a free OpenRouter key should work. In the trial, playground runs failed because no provider was configured. No confidence interval was found.

## 4. "Safe to route cheap?" per task type

- Verdict: **Possible with setup**
- No per-task-type routing decision was found. It could be computed from exported data.

---

## Conclusion

| Question | Verdict |
|---|---|
| 1. Cost per task | Partly built in |
| 2. Cache-break cause | Partly built in |
| 3. Quality gap with interval | Possible with setup |
| 4. Safe to route cheap | Possible with setup |

**Is there a real gap?** **Partly.** Phoenix covers much of the raw data and evaluation tooling. What wasn't found is the last step: naming what broke the cache, and a per-task-type safe / risky / unknown call with an interval. That is a narrower difference than first claimed, and a fair test still needs hands-on use with a model that reports cached tokens.

*Limits: one tool, a short trial and a code search. "Not found" doesn't mean "not there". Langfuse wasn't tried.*
