# Finding: is a 1.7B model safe for support-ticket work?

**Status: audit data complete, not independently reviewed.**
Data: 144 finished tasks, 3–11 Dec 2026. Text corrected 24 Dec 2026 after a self-review: see [Corrections](#corrections-24-dec-2026).

## The question

LLM routers send easy requests to cheap models to save money. Is a small, cheap model really "as good" as a large one on customer-support work, and does the answer differ between **classifying** a ticket and **writing** a reply?

## Setup

| | |
|---|---|
| Cheap model (what the "router" sends everything to) | `liquid/lfm-3-1.7b:free` (1.7B parameters), via OpenRouter |
| Reference model (the baseline, not "the truth") | `nvidia/nemotron-3-ultra-550b-a55b:free` (550B), via OpenRouter |
| Judge model (for answers that don't match exactly) | **the same 550B model**, so on replies it graded its own answers (see Limits) |
| Workload | `scripts/workload.py`, seed 42: generated customer-support tickets in 5 categories (billing, technical, account, shipping, refund), some with distractor words. Built from only **30 templates**, so many tickets are near-copies or exact repeats |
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
4. **Statistics:** the as-good rate with a 95% Wilson interval per task type. The interval assumes independent tickets, which these are not (see Limits).
   - **SAFE** only if the interval's low end is at or above 95%, counting uncertain verdicts as worse.
   - **RISKY** if the interval's high end is below 95%.
   - **UNKNOWN** otherwise, including fewer than 30 verdicts.
5. **The judge itself is checked** against a person's labels (`scripts/judge_agreement.py`, Cohen's kappa) before its verdicts are relied on.

## How the data built up (3–11 Dec 2026, 144 finished tasks)

| Task type | Verdicts | As good as reference | Worse | Uncertain | 95% CI |
|---|---|---|---|---|---|
| ticket_triage | 97 | 94 (97%: 93 as good, 1 *better*) | 3 | 0 | 91.3% to 98.9% |
| reply_draft | 33 decided | 5 (all judged *better*) | 28 | 13 | 6.7% to 30.9% |

- **Replies-only batches:** once the triage result had settled, reply drafts were sent on their own (`--reply-share 1`, seed 43, tickets `wl-43-0` to `wl-43-23`, on 10 Dec), with their last replays on 11 Dec. Those ticket IDs can't overlap the seed-42 tickets.

### Judge vs human

One person (the author) labelled a sample of the judged pairs with `scripts/judge_agreement.py`: no verdict shown, and the routed answer on side A or B by a fixed hash of the call. 20 of 23 pairs could be read.

| | Reply drafts | Triage | All |
|---|---|---|---|
| Pairs labelled | 16 | 4 | 20 |
| Person rated the 1.7B answer worse | **14 of 16** | 3 of 4 | 17 of 20 |
| Judge and person agree, where the judge decided | 11 of 13 | 4 of 4 | 15 of 17 |
| Cohen's kappa | **−0.08** | 1.00 | 0.43 |

**What this does and doesn't show.** The person, separately from the judge, also found the small model's replies worse in 14 of 16 pairs, which supports the overall direction. It does **not** validate the judge on individual replies: a kappa of −0.08 is no better than chance. Nearly every reply is "worse", so there's too little variety for kappa to be informative. The combined 0.43 comes from adding 4 easy triage pairs and shouldn't be quoted alone.

The picks were read from the answer the labeller kept in each row, and the labeller confirmed them.

### What the verdicts show

- **The errors cluster in one kind of ticket.** All three triage misses are the same template: *"The [product] was delivered late and damaged, I just want my money back."* The ticket describes a **delivery** problem but **asks for a refund**.
  - On that pattern the 1.7B model said **shipping** 3 times out of 8. The correct answer, and the 550B model's, is **refund**.
  - On the other 89 triage tickets it was **89 of 89** as good or better.
  - A single average (97%) hides this. It is still one template, so it shows one weak spot, not how common such spots are.
- **Two separate checks agree on all three misses** (`wl-42-42`, `wl-42-83`, `wl-42-108`): shadow sampling's judge marked each one *worse*, and the workload's ground truth separately reported each as `ticket_misrouted`. These are the only three misrouted signals.
- **The reference model was wrong once, and the audit caught it.** For `wl-42-111`, *"My order arrived fine, but the receipt charges me for express shipping I did not choose."*, the correct category is **billing**. The 1.7B model said billing, the 550B model said **shipping**, and the judge rated the small model **better**. This is why the reference is treated as a baseline, not the truth.
- **Ground truth for triage:** 94 of 97 correct. The delayed-signal rate is 3% of 97 tasks (95% CI 1% to 9%).
- **Reply drafts:** the judge rated 5 of the 1.7B replies **better** than the 550B replies, in both answer orders. The other 28 decided replies were worse; 13 more were uncertain.
- **Excluded from replay:** 16 calls that hit a short rate limit and were retried. They have no answer to compare.
- **Batches:** day 4 ran two batches on 6 Dec (tickets 50–79), day 5 a batch of 10 (tickets 80–89), day 6 tickets 90–104, and day 7 tickets 105–119. Each ticket ID was sent once, but the texts repeat: the 97 triage verdicts cover 61 different texts, and the 46 reply verdicts cover 38.

## Results

| Task type | As good as the reference | 95% interval | Call (5% tolerance) |
|---|---|---|---|
| ticket_triage | 94 of 97 (97%) | 91% to 99% if tickets were independent; the true uncertainty is wider | **UNKNOWN**: close, but not proven within 5% |
| reply_draft | 5 of 46 (11%), with 28 worse and 13 uncertain | 5 of the 33 decided is 15% (7% to 31%) | **RISKY**: keep on a stronger model |

**Do the calls survive the weak points?**
- **Replies: yes.** Even counting all 13 uncertain replies as good gives 18 of 46 (39%, 95% interval 26% to 54%), still far below the 95% bar.
- **Triage: yes, it stays UNKNOWN.** Counting templates instead of tickets, 29 of 30 had no miss (95% interval 83% to 99%).

## Conclusion

On this workload, sending everything to a 1.7B model instead of a 550B model is **two decisions, not one**:

1. **Classifying tickets:** the small model was as good on 94 of 97 tickets, but that is **not proven safe** at a 5% tolerance. All 3 misses came from one template, a delivery story that asks for a refund (3 wrong out of 8). An average alone would hide that. Once, the small model was right where the large one was wrong.
2. **Writing replies:** the judge rated the small model's reply as good or better in 5 of 46 cases, and couldn't decide 13. That is **RISKY**, and the author's own labels point the same way (worse in 14 of 16).

**What a team could take from this:** test a cheap model per task type rather than on average, and look at *which* requests fail. These numbers shouldn't be carried over to another workload.

## Limits (read before quoting any number)

- **Generated tickets, not real customer data.** A real support queue is messier. The result holds for this workload only.
- **The tickets are not independent.** They come from 30 templates: 97 triage verdicts cover 61 different texts, and 46 reply verdicts cover 38. Repeats make the intervals look narrower than they should be.
- **The reference model is a baseline, not the truth.** "As good as reference" isn't "correct". For triage, the known right answers back it up; for replies there is no ground truth.
- **Free models:** availability and rate limits shaped the batch sizes, and a model's behaviour can change between days.
- **One cheap model, not a commercial router.** This measures "send everything to a 1.7B model", not a specific vendor's routing decisions.
- **The judge is also the reference model.** On replies, the 550B model compared its own answer with the small model's, and may prefer its own style. Asking twice with the sides swapped removes position bias, not this one. A different judge model is the most useful next check.
- **The human check is small:** one labeller, who is also the author, and 16 reply pairs.
- **Batches were not fixed in advance.** Results were read daily, and replies-only batches were added until 30 were decided.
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

## Corrections (24 Dec 2026)

A self-review before sharing found these problems in earlier versions of this page:
- The repeated tickets and the judge being the reference model were not listed as limits.
- "15% as good" for replies was shown without saying that it leaves out 13 uncertain replies.
- The judge check quoted a kappa of 0.43 for all pairs. For replies alone it is −0.08.
- "Two independent checks" now reads "two separate checks", and the claim that a "whole ticket type" is misrouted was removed (it was 3 of 8).

The data and the UNKNOWN / RISKY calls did not change.
