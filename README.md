# RouteAudit

[![tests](https://github.com/maaz098123/RouteAudit/actions/workflows/tests.yml/badge.svg)](https://github.com/maaz098123/RouteAudit/actions/workflows/tests.yml) [![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**An open-source, vendor-neutral audit tool for LLM routers.**

LLM routers (like Tokenless, Conifer or OpenRouter's auto router) promise to cut inference costs by sending each request to the cheapest model that can handle it. RouteAudit sits between your app and the router, logs every call, and checks whether those savings are real once you count the costs routers hide.

> Status: early and experimental. Built as a learning project and tested on free OpenRouter models, a real router (`openrouter/free`) and a mini router of my own. Findings below come from my own test runs on generated tickets, not from production traffic.

---

## The problem

Teams switch to an LLM router to save money, but:

- **Switching models mid-conversation breaks the prompt cache.** Cached input tokens are heavily discounted. When the router moves a conversation to a different model, the new model has never seen it, so the whole history is paid for again at full price. A "cheaper" model can end up costing more.
- **A cheaper model can silently give worse answers.** The API still returns `200 OK` and fluent text, so nothing alerts you.

Most dashboards only show isolated API calls and average costs, so they miss the hidden cache penalties and quality drops that happen across multi-turn sessions.

## Who it's for

AI startups and agent builders spending $10k–$50k+/month on LLM calls who switched to a router because it promised large savings, but can't independently check whether those savings hold up after cache breaks and retries, or whether quality dropped.

---

## What RouteAudit measures

| Metric | What it means | Status |
|---|---|---|
| **Cache-break cost** | Extra dollars paid when a model switch throws away cached context | ✅ Working |
| **Usage sanity check** | Flags usage numbers that can't be true (e.g. reasoning tokens > completion tokens) | ✅ Working |
| **Quality delta** | Is the router's answer as good as a reference model's? Shadow sampling replays a sample of requests, compares the answers and reports the rate with a 95% confidence interval | ✅ Working |
| **Cost per task** | Spend per attempt, per finished task and per successful task, retries and failed tasks included | ✅ Working |
| **Delayed quality signal** | Later outcomes (reopened ticket, reverted commit) tied to the model that gave the final answer | ✅ Working |

## How it works

```
your app  ──►  RouteAudit proxy  ──►  router (OpenRouter / Tokenless / ...)
                     │
                     ▼
              SQLite log (routeaudit.db)
       model asked for vs model used, tokens,
       cached tokens, reasoning tokens, cost, latency
                     │
                     ▼
        detectors + report  (scripts/report.py)
```

1. **Proxy** (`proxy/main.py`): an OpenAI-compatible endpoint (`POST /v1/chat/completions`). It forwards each request unchanged and returns the router's answer unchanged, so the app doesn't notice it's there.
2. **Logging** (`proxy/db.py`): every call is saved with the requested model, the model the router actually picked, token counts (including cached and reasoning tokens), cost, latency and a session ID.
3. **Detectors** (`scripts/`): read the log and find problems.
   - **Cache-break rules:**
     - **Model switch:** the model changed from the previous turn **and** cached tokens dropped. Tokens lost = previous cached − current cached (a lower bound).
     - **Prompt change:** same model, but an earlier part of the prompt was edited instead of only added to (a timestamp in the system prompt, an edited earlier message, a reordered tool list). Tokens lost = *up to* the previous prompt's size − current cached (an upper bound).
     - Both are reported as *observed* (the change and the loss happened together), not confirmed by a controlled test.
   - **Cost:** tokens lost × (normal input price − cached input price), using live prices from OpenRouter's public models API.
4. **Mini router** (`proxy/mini_router.py`): a tiny router for testing. Send `"model": "routeaudit/auto"` and the proxy picks a cheap or strong model per turn, the same way real routers do.

---

## Findings so far

### Main finding: a 1.7B model vs a 550B model on support tickets (Dec 2026, $0, not yet reviewed)

144 generated support tickets were sent to `liquid/lfm-3-1.7b:free` through RouteAudit and compared against `nvidia/nemotron-3-ultra-550b-a55b:free`:

| Task | As good as the 550B model | 95% CI | Call (5% tolerance) |
|---|---|---|---|
| Classifying tickets | 97% (94 of 97) | 91% to 99% | UNKNOWN: close, but not proven safe |
| Writing replies | 15% (5 of 33) | 7% to 31% | **RISKY**: keep on a stronger model |

- **The misses weren't random.** All 3 classification misses were the same kind of ticket: a delivery story that asks for a refund (wrong 3 times out of 8, against 0 out of 89 elsewhere). A "97% accurate" average hides that.
- **Two independent checks agreed on every miss:** shadow sampling, and the ground-truth "misrouted" signal.
- **A person checking a blind sample** agreed with the judge model on 15 of 17 decided pairs (Cohen's kappa 0.43), and rated the small model's answer worse in 17 of 20.

Full method, numbers and limits: [docs/FINDING.md](docs/FINDING.md). A hands-on comparison with Arize Phoenix (none of RouteAudit's four questions built in) is in [docs/WEEK0.md](docs/WEEK0.md).

From my own earlier test runs (free OpenRouter models, small sample, so treat these as signals, not conclusions):

**1. Per-turn routing causes cache breaks.**
In a 4-turn conversation sharing a ~1,500-token system prompt, cached tokens went `0 → 1536 → 1536`. On turn 4, my mini router saw a "harder" question ("Summarise…"), switched to a different model, and cached tokens dropped to **0**. The routing decision looked sensible, but it threw the cache away, and the stronger model's answer was essentially the same as the cheap model's earlier answers.

**2. Reported usage numbers don't always add up.**
Reasoning tokens are supposed to be part of completion tokens, so `reasoning > completion` should be impossible. In my logs, **11 of 25 calls** reported exactly that. This may be a provider counting reasoning separately rather than a billing error, but either way, token numbers can't be assumed to mean the same thing across models, and cost estimates built on them can be off.

**3. The same prompt can cost very different amounts.**
Sending the identical prompt three times gave the identical 5-word answer, but used **232, 684 and 669 reasoning tokens** (about 3× variation), with latency from 7 to 15 seconds. Budgeting on "average tokens per request" hides this.

**Why the dollar amounts are small:** these tests used cheap models and short conversations. The same formula applied to a 50,000-token agent conversation on a frontier model (normal vs cached price gap around $2.70 per 1M tokens) gives roughly **$0.135 per cache break**, and that adds up quickly at thousands of conversations a day.

### Example report

```
================================================================
  ROUTEAUDIT REPORT
================================================================
  Calls logged            25
  Failed calls            0
  Impossible usage rows   11   (reasoning > completion)
  Reported spend          $0.000000
  Conversations           6

  CACHE BREAKS
  Sessions with a break   3 of 6
  Total cache breaks      3
  Cached tokens lost      4608
  Extra cost              $0.000138

  WORST MODEL SWITCHES (by extra cost)
  dots-studio/dots-3-note-preview:free -> nvidia/nemotron-3.5-lightning:free
      3 break(s), 4608 tokens lost, $0.000138 extra
================================================================
```

(Free models cost $0, so extra cost is calculated at the paid version's price where OpenRouter lists one: "what this would cost a paying customer.")

---

## Quick start

**Requirements:** Python (tested on 3.14; older versions are untested) and an [OpenRouter](https://openrouter.ai) API key (free models work).

**1. Install** (PowerShell; the bash lines are in comments):

```powershell
git clone https://github.com/maaz098123/RouteAudit.git
cd RouteAudit
python -m venv .venv
.venv\Scripts\Activate.ps1          # bash: source .venv/bin/activate
pip install -r requirements.txt
Copy-Item .env.example .env         # bash: cp .env.example .env
```

**2. Check it works**, with no key and no network needed:

```bash
python -m pytest tests
```

**3. Configure:** open `.env` and set `ROUTER_API_KEY` to your OpenRouter key.

**4. Start the proxy** (terminal 1):

```bash
uvicorn proxy.main:app --reload --port 8001
```

**5. Run a test conversation and the report** (terminal 2, with the venv activated):

```bash
python scripts/multi_turn.py      # 4-turn conversation through the mini router
python scripts/report.py          # summary of everything logged so far
```

To use RouteAudit with your own app, point the app's OpenAI base URL at `http://localhost:8001/v1`. To group the turns of a conversation, send an `x-session-id` header.

### Quality: shadow sampling

Is the cheaper model's answer as good as a stronger one's? Shadow sampling answers that on your own logged traffic, as an offline job that never sits in your app's request path. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it works.

1. Add the reference model to `.env` (and optionally a separate judge model):

```
REFERENCE_MODEL=<a strong model ID from https://openrouter.ai/models>
JUDGE_MODEL=<a strong model ID; defaults to REFERENCE_MODEL>
```

2. Run it whenever you like, then look at the report:

```bash
python scripts/shadow.py --rate 0.05 --max 100 --max-usd 1.00
python scripts/report.py
```

It takes a fixed random 5% of logged calls and skips any that aren't safe to replay: tool use, failed calls, prompts with an email address or a long number, and calls your app marked with the header `x-routeaudit-replay: deny`. It replays the rest on the reference model and compares the two answers. Exact checks come first (same answer, valid JSON); otherwise a judge model compares them twice, in both orders, and anything it can't decide consistently is reported as uncertain.

The report shows, per task type (send the header `x-task-type: triage`, for example) and per model actually used, how often the routed answer was as good as the reference's, with a 95% confidence interval. Below 30 verdicts the result is reported as **unknown**.

Each task type then gets a call: **SAFE** to route to that model, **RISKY** (pin it to a stronger model), or **UNKNOWN** (not enough evidence). `SAFE_TOLERANCE` in `.env` sets how far below the reference a model may be (default 5%). Choose it before looking at the results. The call is conservative both ways:
- **SAFE** needs the whole 95% confidence interval at or above the bar, even when every uncertain verdict is counted as worse.
- **RISKY** needs the whole interval below the bar.
- Anything in between is **UNKNOWN**.

19 good answers out of 20 is UNKNOWN, not SAFE.

**Privacy:** sampled requests are sent to the reference and judge providers. Keep the rate small, and mark calls that must never leave your system with `x-routeaudit-replay: deny`.

**Can you trust the judge?** Check it against your own judgement on a sample:

```bash
python scripts/judge_agreement.py export --n 50 --out judge_sample.csv
# open judge_sample.csv and put A, B or SAME in the your_pick column, then:
python scripts/judge_agreement.py score judge_sample.csv
```

The file hides the judge's verdict and puts the routed answer on side A or B at random, so neither can sway you. The score step reports how often you and the judge agreed (with a 95% interval) and Cohen's kappa. Below about 0.4, don't rely on the judge's verdicts for that workload. The CSV holds real prompts from your traffic; it is git-ignored, so don't share it.

### A first real audit: the ticket-triage workload

`scripts/workload.py` acts as a realistic app: customer-support tickets go through the proxy to the router.
- **Triage tasks** have a known right category. An answer that isn't a category is retried. A valid but wrong category is reported later as a `ticket_misrouted` signal, like a reopened ticket.
- **Reply drafts** are open-ended, so shadow sampling needs its judge for them.

With the proxy running:

```bash
python scripts/workload.py --model openrouter/auto --tasks 300 --max-usd 2.00
python scripts/shadow.py --rate 1 --max 300 --max-usd 2.00
python scripts/report.py
```

Set `REFERENCE_MODEL` (and ideally a strong `JUDGE_MODEL`) in `.env` first. Both `--max-usd` caps stop a run before it spends more.

**Doing it for free.** OpenRouter's free models cost nothing, but they have a daily request limit, and a strong free model is sometimes overloaded. So spread the audit over several days:
- In `.env`, use the strongest free model as reference and judge, e.g. `REFERENCE_MODEL=nvidia/nemotron-3-ultra-550b-a55b:free` (check the current list at https://openrouter.ai/models).
- Start with one cheap free model instead of a router. That makes the clearest first finding ("is a small model safe for ticket triage?"), and about 40 tasks are enough for a verdict on triage.
- Each day, send a small batch and continue where you stopped. The workload prints the next `--offset`:

```powershell
python scripts/workload.py --model liquid/lfm-3-1.7b:free --tasks 15 --offset 0
```
```powershell
python scripts/shadow.py --rate 1 --max 15
```
```powershell
python scripts/report.py
```

Replays that fail because of the daily limit or an overloaded model are retried automatically the next time you run `shadow.py`.

**Only one task type needs more data?** Use `--reply-share 1` to send only reply drafts (or `0` for only triage), with a **new `--seed`** so the ticket IDs never repeat earlier ones. Reply drafts cost about 4 free requests each (the app call, the replay, and 2 judge calls), so keep the batch to about 12 a day:

```powershell
python scripts/workload.py --model liquid/lfm-3-1.7b:free --tasks 12 --seed 43 --reply-share 1 --offset 0
``` Each task uses roughly 2–3 free requests: the app call, any retry, the replay, and for reply drafts the judge.

### Delayed quality signals

Some problems only show up later: a support ticket gets reopened, a commit gets reverted. When that happens, tell RouteAudit, days later if needed:

```bash
curl -X POST http://localhost:8001/routeaudit/tasks/<task id>/signal \
     -H "Content-Type: application/json" -d '{"signal": "ticket_reopened"}'
```

Use `"bad": false` for a good sign, e.g. `{"signal": "customer_thanked", "bad": false}`. The report credits each task to the model that gave its final answer, and shows per task type and model the share of tasks that got a bad signal, with a 95% interval ("unknown" below 30 tasks). This is **observational**: the router chose which tasks each model got, so a gap between models is a lead to check with shadow sampling, not proof that routing caused it.

### Cost per task

RouteAudit never guesses which calls belong together. To measure cost per task, the app tells it:

1. Send `x-task-id: <your task id>` on every call of the task, and optionally `x-attempt: 1`, `2`, ... when it retries the task. Send `x-attempt` on every call of a task or on none of them.
2. When the task ends, report how it ended:

```bash
curl -X POST http://localhost:8001/routeaudit/tasks/<task id>/outcome \
     -H "Content-Type: application/json" -d '{"outcome": "success"}'
```

`outcome` is `success`, `failed` or `abandoned`. Reporting again overwrites the earlier outcome.

`scripts/report.py` then shows cost per attempt, per finished task and per successful task, next to the success, failure and abandon rates. Every call of a task counts, retries and failures included. Tasks with no outcome yet are listed separately and kept out of the ratios, because they haven't finished spending. Calls without a task id are counted on their own line.

## Testing

```bash
python -m pytest tests            # offline: fake routers, temp database, ~20 s
```

**Planted-regression tests** (`tests/test_planted_regression.py`). An audit tool that is wrong is worse than none, so RouteAudit is tested against a fake router with defects planted on purpose (`tests/planted_router.py`). The fake router simulates per-model prompt caching and keeps its own ledger of what it really charged and lost, and the tests check RouteAudit's numbers against that ground truth:

| Planted defect | What RouteAudit must do | Result |
|---|---|---|
| None (clean router) | Report no cache breaks, no retries, no failures | ✅ stays quiet |
| Model switch mid-conversation | Find every switch, nothing extra | ✅ 20 of 20 found |
| 15% of calls fail at random, app retries | Attempts, outcomes and spend match the router's ledger; cost per successful task goes up | ✅ exact match, cost per successful task ×1.16 |
| Timestamp in the system prompt | Notice the lost cache | ✅ 60 of 60 found, all "system prompt changed" |

The tests were also checked the other way round: with the detector deliberately broken, or failed calls deliberately dropped, they fail.

They also showed that the cache-break estimate is a **lower bound**: it counts about 70% of the real loss in the simulation, because the old model would also have cached the previous turn's new messages.

**Live tests** (`tests/test_live.py`) run the real proxy against the real router in `.env`, using free models and dummy prompts. They're skipped unless you opt in:

```powershell
$env:ROUTEAUDIT_LIVE = "1"; python -m pytest tests/test_live.py -v -s; Remove-Item Env:ROUTEAUDIT_LIVE
```

They check real usage fields, real error responses, a real router (`openrouter/free`, where RouteAudit must log the model the router actually chose), streaming, and the README's multi-turn cache experiment end to end.

**Load test** (`scripts/load_test.py`) starts the real proxy in front of a local fake router that answers after 0.5 s. It sends the same requests directly and through the proxy, and checks that every call was logged. No network or API key is used.

```bash
python scripts/load_test.py --requests 500 --concurrency 50
```

Results on one Windows laptop (1 Dec 2026), with the load generator, fake router and proxy all on the same machine:

| Scenario | Delay added by RouteAudit | Calls logged |
|---|---|---|
| 50 concurrent, 2k-token prompts | about +5 ms median, throughput about equal to direct | 500 of 500 |
| 20 concurrent, 100k-token prompts | about +136 ms median | 200 of 200 |
| 200 concurrent | not measurable: the direct path also failed, so the test machine itself is the limit | n/a |

**Streaming (`stream: true`)** is passed to the app chunk by chunk as it arrives. When the stream ends, the call is logged with the model and usage from the router's last chunk. A stream that breaks off, or an app that disconnects partway, is still logged, with the reason. Live on OpenRouter, the first chunk of a 15-second answer reached the app after about 1 s. Before this fix it arrived only when the whole answer was done. A router that sends no usage in its stream is logged as unpriced: OpenAI's own API does this unless the app sets `stream_options.include_usage`.

Limits these tests found, which are not fixed yet:
- **The log grows fast.** Full request and response bodies are stored: about 400 KB per call for 100k-token prompts, and a long streamed answer stores every chunk.
- **One process handles roughly 80 requests per second** in this setup. Higher volume needs a bigger test machine to measure. Free models get retired, so run them when something looks off. A rate-limited or retired model shows as a skip with the router's message. On 30 Nov 2026 all three passed on OpenRouter and reproduced finding 1 (`0 → 1536 → 1536 → 0` on the switch).

## Scripts

| Script | What it does |
|---|---|
| `scripts/test_call.py` | Sends one request through the proxy |
| `scripts/multi_turn.py` | Sends a 4-turn conversation with one session ID |
| `scripts/show_calls.py` | Shows the last 10 logged calls |
| `scripts/show_session.py <id>` | Shows every turn of one conversation |
| `scripts/find_cache_breaks.py <id>` | Finds cache breaks in one conversation, with cost |
| `scripts/report.py` | One-screen summary across the whole database |
| `scripts/pricing.py <model>` | Looks up a model's normal and cached prices |

---

## Roadmap

- [x] Streaming support (`stream: true`)
- [ ] Option to store only a sample of full request/response bodies, to keep the log small
- [x] Timeout and error handling, so the proxy never hangs on a slow router
- [x] Safe-to-route-cheap report per task type
- [x] Delayed quality signal: attach later outcomes (reopened ticket, reverted commit) to the model that answered
- [x] Cost per task, including retries and failed tasks
- [ ] Tell "this switch broke the cache" apart from "this model never caches"
- [x] Detect cache breaks without a model switch (timestamp, edited system prompt or earlier message, reordered tools)
- [x] Planted-regression tests for cache breaks and cost per task
- [x] Quality delta via shadow sampling, with a planted quality regression test
- [x] Tooling to measure how often the judge agrees with human ratings (the labelling itself is up to you)
- [ ] Test real routers: OpenRouter auto, Tokenless, Conifer
- [ ] Redact API keys and sensitive content from logs

## Security notes

- API keys live only in `.env`, which is git-ignored. They are never written to the database.
- The log stores full request and response bodies so they can be re-sent for shadow sampling. Don't run RouteAudit on sensitive production data until redaction is added.

## Author

Built by Maaz ([@maaz098123](https://github.com/maaz098123)), Computer Science student in Malaysia. Feedback and issues are welcome, especially from teams running LLM routers in production.

## License

MIT: see [LICENSE](LICENSE). You may use, copy and change RouteAudit freely, including commercially, as long as the license notice is kept.