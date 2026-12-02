# RouteAudit architecture

How the parts fit together, what runs where, and the rules that keep it that way.

## The one rule

RouteAudit has two sides, and they never mix:

| Side | Runs | Job | Must never |
|---|---|---|---|
| **Hot path**: `proxy/` | on every app request | forward the request, pass the answer back unchanged, write one log row | call extra models, analyse, or slow the app down |
| **Offline side**: `scripts/` | when you run it (by hand or on a schedule) | read the log, replay, score, report | sit in the app's request path |

The SQLite file `routeaudit.db` is the only link between the two. The proxy writes `calls` and `task_outcomes`; the offline side reads them and writes only its own table, `shadow_results`.

---

## 1. Who runs where

```mermaid
flowchart LR
    subgraph USER["Your machine"]
        APP["Your app"]
        subgraph HOT["Hot path"]
            PROXY["RouteAudit proxy<br/>proxy/main.py"]
        end
        DB[("routeaudit.db<br/>calls, task_outcomes,<br/>shadow_results")]
        subgraph OFF["Offline side"]
            REPORT["report.py<br/>cost per task, cache breaks,<br/>quality"]
            SHADOW["shadow.py<br/>sample, replay, score"]
        end
    end
    subgraph EXT["External providers"]
        ROUTER["Router / gateway<br/>e.g. OpenRouter"]
        REF["Reference model"]
        JUDGE["Judge model"]
    end

    APP -- "request + x-task-id, x-attempt, x-session-id,<br/>x-task-type, x-routeaudit-replay" --> PROXY
    PROXY -- "forward unchanged" --> ROUTER
    ROUTER -- "answer + model used + usage" --> PROXY
    PROXY -- "answer, unchanged" --> APP
    PROXY -- "1 row per call" --> DB
    APP -- "task outcome" --> PROXY
    DB --> REPORT
    DB -- "sampled requests" --> SHADOW
    SHADOW -- "replay, direct (NOT via proxy)" --> REF
    SHADOW -- "compare two answers" --> JUDGE
    SHADOW -- "verdicts" --> DB
```

Replays go **straight to the provider, not through the proxy**. Otherwise they would be logged as app traffic and distort cost per task and the cache detector. A test checks that a shadow run leaves `calls` byte for byte unchanged.

## 2. What happens on one app request (hot path)

```mermaid
sequenceDiagram
    participant App
    participant Proxy as RouteAudit proxy
    participant Router
    participant DB as routeaudit.db

    App->>Proxy: POST /v1/chat/completions (+ headers)
    Proxy->>Router: same body (routeaudit/auto picks a model first)
    alt normal answer
        Router-->>Proxy: JSON answer
        Proxy->>DB: log row (model used, tokens, cached, cost, bodies, headers)
        Proxy-->>App: same JSON
    else stream: true
        loop each chunk
            Router-->>Proxy: chunk
            Proxy-->>App: same chunk, immediately
        end
        Proxy->>DB: log row (model + usage from the last chunk)
    else router fails or times out
        Proxy->>DB: log row (status 502 / 504, error)
        Proxy-->>App: error
    end
    Note over App,Proxy: later: POST /routeaudit/tasks/{id}/outcome
```

## 3. Shadow sampling pipeline (`scripts/shadow.py`)

```mermaid
flowchart TD
    A["calls not yet scored or excluded<br/>(failed replays are retried)"] --> C{"In the sample?<br/>hash(call id) under --rate"}
    C -- no --> X6["skipped this run (no row written)"]
    C -- yes --> B{"Safe to replay?"}
    B -- "failed call, or no text answer" --> X1["excluded: not_answered"]
    B -- "uses tools / tool calls" --> X2["excluded: tools"]
    B -- "app sent x-routeaudit-replay: deny" --> X3["excluded: app_denied"]
    B -- "email or 9+ digit number in the prompt" --> X4["excluded: sensitive"]
    B -- "answered by the reference model" --> X5["excluded: is_reference"]
    B -- yes --> D["Replay on reference model<br/>same body, stream off, direct to provider"]
    D -- "provider error" --> X7["failed (retried next run)"]
    D --> E{"Score the pair"}
    E -- "JSON requested and only one is valid" --> F["verdict from the check"]
    E -- "same text after normalising" --> F
    E -- "otherwise" --> G["judge model, asked twice<br/>with the answers swapped"]
    G -- "both orders agree" --> F
    G -- "they disagree, or no usable reply" --> H["verdict: uncertain"]
    F --> I[("shadow_results")]
    H --> I
    X1 & X2 & X3 & X4 & X5 & X7 --> I
    I --> R["report.py QUALITY:<br/>per task type and model: as-good rate, 95% interval,<br/>'unknown' below 30 verdicts; exclusions by reason"]
```

The sample is drawn first and the safety checks come second. Each safe call has the same chance of being picked either way, but this order means only sampled calls have their full bodies read, and nothing is written for calls that weren't picked.

---

## 4. Components

| File | Side | Responsibility |
|---|---|---|
| `proxy/main.py` | hot path | forward, stream, log; outcome endpoint; reads the app's headers |
| `proxy/db.py` | shared | schema, migrations, one fast WAL connection (used by both sides, each in its own process) |
| `proxy/mini_router.py` | hot path (testing) | `routeaudit/auto`, a toy router |
| `scripts/shadow.py` | offline | sample, filter, replay, score, store |
| `scripts/report.py` | offline | cache breaks, cost per task, quality |
| `scripts/pricing.py` | offline | prices from OpenRouter |
| `scripts/load_test.py` | offline | proxy overhead and lost-log check |
| `tests/` | tests | fake routers with planted defects, live tests (opt-in) |

## 5. Data model

```mermaid
erDiagram
    calls ||--o| task_outcomes : "task_id"
    calls ||--o| shadow_results : "id = call_id"
    calls {
        int id PK
        text task_id
        int attempt
        text session_id
        text task_type "x-task-type"
        int replay_allowed "0 if x-routeaudit-replay: deny"
        text requested_model
        text model_used
        int status_code
        real cost_usd
        text request_body
        text response_body
    }
    task_outcomes {
        text task_id PK
        text outcome "success | failed | abandoned"
    }
    shadow_results {
        int call_id PK
        text status "scored | excluded | failed"
        text reason "why excluded, or the error"
        text reference_model
        text reference_answer
        text scorer "json_valid | exact_match | judge"
        text verdict "as_good | better | worse | uncertain"
        real audit_cost_usd "replay + judge"
        text created_at
    }
```

New columns are added by `init_db()` with `ALTER TABLE`, so existing databases keep their rows. Calls logged before `replay_allowed` existed have it empty, which counts as allowed: the app couldn't opt out back then either.

---

## 6. Shadow sampling decisions

**Where it runs.** `python scripts/shadow.py --rate 0.05 --max 100 --max-usd 1.00`. Nothing runs inside the proxy. Run it once, or on a schedule.

**Sampling.** A call is in the sample when `hash(call id)` falls under the rate. The same call is always in or out, so re-runs don't re-pay, and raising the rate from 5% to 10% keeps the first 5%. Calls already scored or excluded are skipped; failed replays are retried.

**Never replayed**, with the reason counted in the report (problem doc 2.2, feature 1):
- failed calls, or calls with no text answer (nothing to compare)
- tool use (`tools`, `functions`, `tool_calls`, `role: tool`): replaying could trigger real actions, and RouteAudit never runs tools
- calls the app marked `x-routeaudit-replay: deny`
- prompts with an email address or a 9+ digit number (cards, phones, IDs). This is a safety net, not a guarantee.
- calls the reference model answered itself

**Replay.** Same body, `model` = reference, streaming off. It goes directly to the provider with the key in `.env` and is never logged in `calls`. A single step is replayed: in multi-turn agents the paths can diverge later (doc limit 2.5).

**Scoring** (doc 2.5: deterministic checks first, the judge last):
1. JSON was requested (`response_format`) and only one answer is valid JSON → `worse` or `better`.
2. Same text after normalising (case, spaces, final full stop) → `as_good`.
3. Otherwise the judge model compares the answers **twice, swapping their positions**. If both orders agree, that's the verdict. If they disagree, or the reply is unusable, the verdict is `uncertain`, never a guess.

**Statistics.** Per task type × model actually used: as-good rate = (`as_good` + `better`) / decided verdicts, with a **95% Wilson interval**. Below 30 decided verdicts the result is **unknown**: 19 of 20 gives 76% to 99%, too wide to call anything safe. `uncertain` verdicts are shown separately. The report also states "evaluated X of Y calls" and the exclusions by reason. Paired comparisons on the same request mean the router's selection bias (easy requests going to cheap models) can't inflate the rate.

**Safe to route cheap** (doc feature 5, `safe_to_route()` in `report.py`). The bar is `1 − SAFE_TOLERANCE`, set in `.env` before you look at results.
- **safe:** the Wilson interval's low end clears the bar, even when every `uncertain` verdict counts as worse.
- **risky:** the interval's high end is below the bar, with `uncertain` verdicts left out.
- **unknown:** anything else, including fewer than 30 verdicts.

Because each side uses the harder assumption, uncertain verdicts can never tip the call either way.

**Cost control.** `--max` caps replays per run, and `--max-usd` stops the run once replay + judge spend reaches the limit. Audit spend is reported apart from app spend.

**Configuration** (`.env` or flags): `REFERENCE_MODEL` (required), `JUDGE_MODEL` (default: the reference). Both use `ROUTER_BASE_URL` / `ROUTER_API_KEY` unless `REFERENCE_BASE_URL` / `REFERENCE_API_KEY` or `JUDGE_BASE_URL` / `JUDGE_API_KEY` are set.

## 7. Guardrails

- The proxy's request path has **no extra network calls**. Shadow sampling only added two header reads to it.
- Existing tables and columns keep their meaning; old databases migrate in place.
- Replays never appear in `calls`. A test checks this byte for byte.
- Every test from before shadow sampling still passes.

## 8. Risks and honest limits

| Risk | Mitigation |
|---|---|
| Sampled app data is sent to the reference and judge providers | small default rate, opt-out header, personal-data filter, runs only when you start it |
| Audit costs money (1 replay + up to 2 judge calls per sampled call) | `--max`, `--max-usd`, audit spend reported separately |
| The judge is biased (position, length, self-preference) | deterministic checks first, position swap, `uncertain` on disagreement. A human-agreement check is still to do. |
| A weak judge marks most open-ended answers `uncertain` | seen live with a free judge model: use a strong judge for real audits |
| The reference model is not "the truth" | reported as "as good as reference", never "correct" |
| Model answers vary between runs, and models change | confidence intervals; replay time stored |
| A single-step replay misses multi-turn effects | stated in the report; delayed outcomes (feature 4) will cover the task level |
| `--max` takes the oldest unprocessed calls first | the sample itself is random; a capped run finishes on the next run |
| `is_reference` compares model names exactly | a provider that reports a dated model name (e.g. `-2026-01-01`) won't match |

## 9. How it is verified

- **Planted quality regression** (`tests/test_shadow.py`): through the real proxy, a fake router answers 20% of arithmetic questions wrong. Shadow sampling measures exactly the planted errors (48 of 200 → 76.0%, 95% CI 69.6% to 81.4%), and a clean router scores 100% with a lower bound above 95%.
- **Biased judge**: a judge that always answers "A" produces `uncertain`, never a verdict.
- **Exclusions**: tool calls, denied calls, emails, card numbers and failed calls are never sent to any provider, and each is counted.
- **Isolation**: the `calls` table is identical before and after a run.
- **Idempotent, retries, budgets**: a second run pays for nothing; failed replays are retried; `--max` and `--max-usd` stop the run.
- **The tests were checked**: with the position swap removed, the exclusions removed, or replays leaking into `calls`, the tests fail.
- **Live** (`ROUTEAUDIT_LIVE=1`): real calls through the proxy, real replays and a real judge on OpenRouter free models.
