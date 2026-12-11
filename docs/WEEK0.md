# Week 0: does an existing tool already do this?

The problem doc says RouteAudit only continues past a small first version if existing tools can't already answer these questions. Try **one** tool hands-on, with the same kind of traffic, and fill in the boxes. Write what you *saw*, not what the docs promise.

**Tool tried:** ☐ Langfuse ☑ Arize Phoenix ☐ other: ________
**Version / cloud or self-hosted:** Phoenix 22.3.0, self-hosted (local, `phoenix serve`) **Date:** 11 Dec 2026

**Setup:** send the ticket-triage workload (`scripts/workload.py`) through the tool, so both tools see the same traffic. Use the tool's own way of capturing calls (its SDK, its OpenAI integration, or its proxy/gateway if it has one).

Verdict for each question: **Built in**, **Possible with setup** (say how much work), or **Not possible**.

---

**What was actually run:** `scripts/week0_phoenix_trace.py`, about 10 traced calls through OpenRouter's free `nvidia/nemotron-3.5-lightning:free` (the default `liquid/lfm-3-1.7b:free` was busy): one task with a retry, and the same 3-turn chat with and without a changing timestamp in the system prompt.

---

## 1. Cost per task, with retries and failures included

**RouteAudit:** groups calls by `x-task-id`, counts every attempt and failed task, and reports cost per attempt, per finished task and per successful task.

- Verdict: ☑ **Possible with setup**
- What I saw: only by tagging calls myself (task ID in metadata) and adding up the costs manually or with a query. No task total or cost per successful task out of the box.

## 2. Which change broke the prompt cache, and what it cost

**RouteAudit:** compares each turn with the previous one; flags model switches and prompt edits (timestamp in the system prompt, edited messages, reordered tools) together with the cached tokens lost and the extra cost.

- Verdict: ☑ **Not possible**
- What I saw: no cached tokens shown and no cause for a drop. (The model used reported 0 cached tokens on every call, in both the stable and the timestamp chat, so there was no drop to explain either.)

## 3. Quality gap against a reference model, with uncertainty

**RouteAudit:** replays a sample of real requests on a reference model, compares the two answers (exact checks first, then a judge asked twice with the answers swapped), and reports the as-good rate with a 95% confidence interval, or "unknown" when there's too little data.

- Verdict: ☑ **Possible with setup**
- What I saw: some re-running of prompts is possible, but it needs paid provider API keys, which I don't have, so those runs kept failing with errors. For shorter answers it worked; for longer answers it got stuck and had issues. No confidence interval and no "not enough data" signal.

## 4. "Safe to route cheap?" per task type

**RouteAudit:** for each task type and model, SAFE / RISKY / UNKNOWN against a tolerance chosen in advance, conservative in both directions.

- Verdict: ☑ **Possible with setup**
- What I saw: no per-task-type routing decision; I'd have to export the data and compute it myself.

---

## Conclusion

| Question | Verdict |
|---|---|
| 1. Cost per task | Possible with setup |
| 2. Cache-break cause | Not possible |
| 3. Quality gap with interval | Possible with setup (needs paid keys) |
| 4. Safe to route cheap | Possible with setup |

**Is there a real gap?** ☑ **Yes**: in this trial Phoenix had none of the four built in, and one (why the cache dropped) not at all. RouteAudit answers all four directly, on free models, from one command each.

**One sentence for the pitch ("why not just use Phoenix?"):** *(draft, edit in your own words)*

> Phoenix shows you what each call did; RouteAudit tells you whether routing to the cheap model was safe, per task type, with confidence intervals, and it runs on free models without paid keys.

*Limits of this check: one tool (Phoenix 22.3.0, self-hosted), one afternoon, about 10 traced calls on free models. Langfuse wasn't tried.*
