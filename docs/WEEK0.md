# Week 0: does an existing tool already do this?

The problem doc says RouteAudit only continues past a small first version if existing tools can't already answer these questions. Try **one** tool hands-on, with the same kind of traffic, and fill in the boxes. Write what you *saw*, not what the docs promise.

**Tool tried:** ☐ Langfuse ☐ Arize Phoenix ☐ other: ________
**Version / cloud or self-hosted:** ________ **Date:** ________

**Setup:** send the ticket-triage workload (`scripts/workload.py`) through the tool, so both tools see the same traffic. Use the tool's own way of capturing calls (its SDK, its OpenAI integration, or its proxy/gateway if it has one).

Verdict for each question: **Built in**, **Possible with setup** (say how much work), or **Not possible**.

---

## 1. Cost per task, with retries and failures included

**RouteAudit:** groups calls by `x-task-id`, counts every attempt and failed task, and reports cost per attempt, per finished task and per successful task.

**Try:** run tasks where some need a retry. Can the tool show the *total* cost of a task across its retries, and cost per *successful* task?

- Verdict: ☐ Built in ☐ Possible with setup ☐ Not possible
- How / what you saw:
- Screenshot or link:

## 2. Which change broke the prompt cache, and what it cost

**RouteAudit:** compares each turn with the previous one; flags model switches and prompt edits (timestamp in the system prompt, edited messages, reordered tools) together with the cached tokens lost and the extra cost.

**Try:** run a conversation where the system prompt changes each turn. Does the tool show cached tokens at all? Does it tell you *why* they dropped?

- Verdict: ☐ Built in ☐ Possible with setup ☐ Not possible
- How / what you saw:
- Screenshot or link:

## 3. Quality gap against a reference model, with uncertainty

**RouteAudit:** replays a sample of real requests on a reference model, compares the two answers (exact checks first, then a judge asked twice with the answers swapped), and reports the as-good rate with a 95% confidence interval, or "unknown" when there's too little data.

**Try:** can the tool re-run logged production calls on another model and compare the answers? Does it give a confidence interval, or one number? Does it say when there isn't enough data?

- Verdict: ☐ Built in ☐ Possible with setup ☐ Not possible
- How / what you saw:
- Screenshot or link:

## 4. "Safe to route cheap?" per task type

**RouteAudit:** for each task type and model, SAFE / RISKY / UNKNOWN against a tolerance chosen in advance, conservative in both directions.

**Try:** can the tool give a per-task-type decision like this, or would you have to export data and compute it yourself?

- Verdict: ☐ Built in ☐ Possible with setup ☐ Not possible
- How / what you saw:

---

## Conclusion

| Question | Verdict |
|---|---|
| 1. Cost per task | |
| 2. Cache-break cause | |
| 3. Quality gap with interval | |
| 4. Safe to route cheap | |

**Is there a real gap?** ☐ Yes: RouteAudit does something the tool can't, namely ________ ☐ Partly ☐ No: the tool already does it, so RouteAudit should become ________ (e.g. a plugin for it)

**One sentence for the pitch ("why not just use ___?"):**

>
