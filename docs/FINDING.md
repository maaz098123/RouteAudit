# Finding: is a 1.7B model safe for support-ticket work?

**Status: in progress. The numbers below are interim and will change; nothing here is a conclusion yet.**
Last updated: 10 Dec 2026, after day 8 (the first replies-only batch) and the judge-vs-human check.

## The question

LLM routers send easy requests to cheap models to save money. Is a small, cheap model really "as good" as a large one on customer-support work, and does the answer differ between **classifying** a ticket and **writing** a reply?

## Setup

| | |
|---|---|
| Cheap model (what the "router" sends everything to) | `liquid/lfm-3-1.7b:free` (1.7B parameters), via OpenRouter |
| Reference model (the baseline, not "the truth") | `nvidia/nemotron-3-ultra-550b-a55b:free` (550B), via OpenRouter |
| Judge model (for open-ended answers only) | the same 550B model |
| Workload | `scripts/workload.py`, seed 42: generated customer-support tickets in 5 categories (billing, technical, account, shipping, refund), some with distractor words |
| Task types | **ticket_triage** (about 80%): one-word category, the right answer known. **reply_draft** (about 20%): a 2–3 sentence reply, open-ended. |
| Safe-to-route tolerance | 5% (`SAFE_TOLERANCE=0.05`), chosen before looking at results |
| Cost | $0: free models only, run in small daily batches because of the free daily limit |
| Runs | one batch per day; all calls through the RouteAudit proxy, logged in `audit/routeaudit.db` |

## Method

1. **The app side** (`workload.py`) sends each ticket through the RouteAudit proxy. A triage answer that isn't a category is retried. A valid but wrong category is recorded as a delayed `ticket_misrouted` signal.
2. **Shadow sampling** (`scripts/shadow.py`, rate 100%) replays every answered call on the reference model, directly at the provider, never through the proxy.
3. **Scoring**, deterministic first:
   - Same answer after normalising → *as good*.
   - Otherwise the judge compares both answers **twice with their positions swapped**. If the two orders disagree, the verdict is *uncertain*, never a guess.
4. **Statistics:** the as-good rate with a 95% Wilson interval per task type.
   - **SAFE** only if the interval's low end is at or above 95%, counting uncertain verdicts as worse.
   - **RISKY** if the interval's high end is below 95%.
   - **UNKNOWN** otherwise, including fewer than 30 verdicts.
5. **The judge itself is checked** against a person's labels (`scripts/judge_agreement.py`, Cohen's kappa) before its verdicts are relied on.

## Interim results (days 1–8: 3–10 Dec 2026, 132 finished tasks)

| Task type | Verdicts | As good as reference | Worse | Uncertain | 95% CI | Call so far |
|---|---|---|---|---|---|---|
| ticket_triage | 97 | 94 (97%: 93 as good, 1 *better*) | 3 | 0 | 91.3% to 98.9% | UNKNOWN: with three misses, SAFE at the 95% bar is out of reach on the free tier |
| reply_draft | 25 decided | 3 (all judged *better*) | 22 | 10 | 4.2% to 30.0% | UNKNOWN: fewer than 30 verdicts |

- **Day 8 sent only reply drafts** (`--reply-share 1`, seed 43, tickets `wl-43-0` to `wl-43-11`), because the triage result had settled and replies still lacked verdicts. Those ticket IDs can't overlap the seed-42 tickets.

### Judge vs human

A person labelled a blind sample of the judged pairs (`scripts/judge_agreement.py`): no verdict shown, and the routed answer on side A or B at random.

| | |
|---|---|
| Pairs labelled | 20 of 23 (3 skipped: the choice couldn't be read) |
| Agreement where the judge decided | **15 of 17 (88%, 95% CI 66% to 97%)** |
| Cohen's kappa | **0.43**: moderate, just above the 0.4 "don't rely on it" line |
| Pairs the judge called uncertain | 3; the person saw a clear winner in all 3 |
| The person's own verdicts | the 1.7B answer **worse in 17 of 20** pairs, better in 3 |

The person and the judge agree on the main result (the small model's replies are mostly worse) and disagree on 2 individual pairs. Kappa is low relative to 88% agreement because almost every pair is "worse", and kappa discounts agreement on a dominant answer as possibly chance. The picks were taken from the answer the labeller kept in each row, and the labeller confirmed they match their choices. One labeller, so this is a first check, not a full calibration.

- **The errors cluster in one kind of ticket.** All three triage misses are the same template: *"The [product] was delivered late and damaged, I just want my money back."* The ticket describes a **delivery** problem but **asks for a refund**.
  - On that pattern the 1.7B model said **shipping** 3 times out of 8. The correct answer, and the 550B model's, is **refund**.
  - On the other 89 triage tickets it was **89 of 89** as good or better.
  - A single average (97%) hides this.
- **Two independent checks agree on all three misses** (`wl-42-42`, `wl-42-83`, `wl-42-108`): shadow sampling's judge marked each one *worse*, and the workload's ground truth separately reported each as `ticket_misrouted`. These are the only three misrouted signals.
- **The reference model was wrong once, and the audit caught it.** For `wl-42-111`, *"My order arrived fine, but the receipt charges me for express shipping I did not choose."*, the correct category is **billing**. The 1.7B model said billing, the 550B model said **shipping**, and the judge rated the small model **better**. This is why the reference is treated as a baseline, not the truth.
- **Ground truth for triage:** 94 of 97 correct. The delayed-signal rate is 3% of 97 tasks (95% CI 1% to 9%).
- **Reply drafts:** the judge rated 3 of the 1.7B replies **better** than the 550B replies, in both answer orders. The other 22 decided replies were worse; 10 more were uncertain.
- **Excluded from replay:** 11 calls that hit a short rate limit and were retried. They have no answer to compare.
- **Batches:** day 4 ran two batches on 6 Dec (tickets 50–79), day 5 a batch of 10 (tickets 80–89), day 6 tickets 90–104, and day 7 tickets 105–119. Tickets 0–119 were each sent exactly once.

**Early signal, not a conclusion:** the small model matches the large one on almost every classification, but fails repeatedly on one specific kind of ticket (a delivery story with a refund request): 3 of 8 there, 0 of 89 elsewhere. It loses on 22 of 25 decided reply drafts, and a person checking a blind sample agreed (17 of 20 worse).

## Results (pending)

*To fill in when the audit finishes: final table, the SAFE/RISKY/UNKNOWN call per task type, and the judge-agreement kappa.*

| Task type | Verdicts | As-good rate | 95% CI | Call |
|---|---|---|---|---|
| ticket_triage | | | | |
| reply_draft | | | | |

Judge vs human: 15 of 17 agreed (88%), Cohen's kappa 0.43 (see "Judge vs human" above).

## Limits (read before quoting any number)

- **Generated tickets, not real customer data.** They're realistic, but a real support queue is messier. The result holds for this workload only.
- **The reference model is a baseline, not the truth.** "As good as reference" isn't "correct". For triage, the known right answers back it up; for replies there is no ground truth.
- **Free models:** availability and rate limits shaped the batch sizes, and a model's behaviour can change between days.
- **One cheap model, not a commercial router.** This measures "send everything to a 1.7B model", not a specific vendor's routing decisions.
- **Reply-draft verdicts rest on one judge model.** They're only as trustworthy as the judge-agreement check shows.
- **Single-turn tasks**, so prompt-cache effects don't show up in this workload.

## Reproduce it

```bash
mkdir audit && cd audit
uvicorn proxy.main:app --app-dir .. --port 8001          # terminal 1
python ../scripts/workload.py --model liquid/lfm-3-1.7b:free --tasks 15 --offset 0   # then +15 each day
python ../scripts/shadow.py --rate 1 --max 15
python ../scripts/report.py
```

`.env`: `REFERENCE_MODEL` and `JUDGE_MODEL` set to `nvidia/nemotron-3-ultra-550b-a55b:free`; the rest as in `.env.example`.
