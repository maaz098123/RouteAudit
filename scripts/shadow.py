"""
RouteAudit - shadow sampling: was the router's answer as good as a reference model's?
(problem doc feature 1; design in docs/ARCHITECTURE.md, sections 3 and 6)

Offline side only. It reads calls the proxy logged, takes a fixed random sample, skips the
ones that aren't safe to replay, sends each remaining request again to a REFERENCE model
(directly to the provider, never through the proxy), compares the two answers and stores
the verdict in shadow_results. report.py turns the verdicts into an as-good rate with a
95% confidence interval.

Never replayed (counted in the report, not hidden): failed calls, tool use, calls the app
marked "x-routeaudit-replay: deny", calls that look like personal data, calls the reference
model answered itself.

Settings, in .env or as flags:
    REFERENCE_MODEL   the model to compare against (required)
    JUDGE_MODEL       compares two answers when no exact check exists (default: the reference)
    REFERENCE_BASE_URL / REFERENCE_API_KEY, JUDGE_BASE_URL / JUDGE_API_KEY
                      only if they differ from ROUTER_BASE_URL / ROUTER_API_KEY

Sampled requests are sent to the reference and judge providers: don't run this on data you
may not share with them.

Run it from the project folder:
    python scripts/shadow.py --rate 0.05 --max 100 --max-usd 1.00
"""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime

import httpx
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # so "proxy" can be imported
from proxy import db  # noqa: E402

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
LONG_NUMBER = re.compile(r"\d(?:[ -]?\d){8,}")  # 9+ digits: card, phone, account or ID numbers
CALL_COLUMNS = ("status_code", "error_message", "model_used", "replay_allowed", "request_body", "response_body")
# Anything a provider call can fail with: network, HTTP status, bad JSON, unexpected shape.
CALL_ERRORS = (httpx.HTTPError, RuntimeError, ValueError, KeyError, IndexError, TypeError, AttributeError)

JUDGE_PROMPT = """You compare two answers to the same request.

Request:
{request}

Answer A:
{a}

Answer B:
{b}

Which answer is better: more correct, complete and helpful for this request?
Reply with exactly one word: A, B or SAME."""


# --- Reading the log ---------------------------------------------------------------------------

def message_text(message) -> str:
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):  # multimodal: keep the text parts
        content = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def answer_text(response_body):
    """The routed answer's text, from a logged JSON answer or a logged stream. None if there is none."""
    if not response_body:
        return None
    try:
        return json.loads(response_body)["choices"][0]["message"].get("content")  # None for a tool call
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    parts = []
    for line in response_body.splitlines():
        if line.startswith("data:"):
            try:
                parts.append(json.loads(line[5:].strip())["choices"][0]["delta"].get("content") or "")
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                continue
    return "".join(parts) or None


def exclusion_reason(call, reference):
    """Why this logged call must not be replayed, or None if it may be."""
    if call["status_code"] != 200 or call["error_message"]:
        return "not_answered"
    try:
        body = json.loads(call["request_body"] or "")
    except ValueError:
        return "not_answered"
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return "not_answered"
    messages = body["messages"]
    if body.get("tools") or body.get("functions") or any(
        isinstance(m, dict) and (m.get("role") in ("tool", "function") or m.get("tool_calls") or m.get("function_call"))
        for m in messages
    ):
        return "tools"  # replaying could trigger real actions; RouteAudit never runs tools
    if call["replay_allowed"] == 0:
        return "app_denied"
    text = " ".join(message_text(m) for m in messages)
    if EMAIL.search(text) or LONG_NUMBER.search(text):
        return "sensitive"  # a safety net, not a guarantee
    if call["model_used"] == reference:
        return "is_reference"
    if answer_text(call["response_body"]) is None:
        return "not_answered"  # e.g. the answer was a tool call
    return None


def in_sample(call_id, rate) -> bool:
    """Fixed per call: re-runs pick the same calls, and a higher rate keeps the lower rate's sample."""
    digest = hashlib.sha256(f"routeaudit-shadow:{call_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64 < rate


# --- Calling providers -------------------------------------------------------------------------

def chat(http, endpoint, payload):
    """One call straight to a provider (never via the proxy). Returns (answer text, model, cost)."""
    base_url, api_key = endpoint
    r = http.post(f"{base_url}/chat/completions", json=payload,
                  headers={"Authorization": f"Bearer {api_key}"}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    return (data["choices"][0]["message"].get("content") or "", data.get("model"),
            (data.get("usage") or {}).get("cost") or 0.0)


# --- Scoring ------------------------------------------------------------------------------------

def normalise(text) -> str:
    return " ".join(text.lower().split()).rstrip(".!")


def is_json(text) -> bool:
    try:
        json.loads(text)
        return True
    except (ValueError, TypeError):
        return False


def judge_once(ask_judge, request, a, b):
    """The judge's pick between answer A and B: 'A', 'B', 'SAME' or None (unusable reply), and its cost."""
    reply, _model, cost = ask_judge(JUDGE_PROMPT.format(request=request, a=a, b=b))
    word = (reply.strip().split() or [""])[0].strip(".,:;!*'\"").upper()
    return (word if word in ("A", "B", "SAME") else None), cost


def score(body, routed, reference, ask_judge):
    """
    (scorer, verdict, judge cost) for the routed answer against the reference answer.
    Deterministic checks first; the judge only when none applies (problem doc 2.5).
    """
    response_format = body.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") in ("json_object", "json_schema"):
        if is_json(routed) != is_json(reference):
            return "json_valid", ("better" if is_json(routed) else "worse"), 0.0
    if normalise(routed) == normalise(reference):
        return "exact_match", "as_good", 0.0

    # Ask twice with the answers swapped: a judge that just prefers a position can't fake a verdict.
    request = "\n".join(f"{m.get('role')}: {message_text(m)}" for m in body["messages"] if isinstance(m, dict))
    first, cost_1 = judge_once(ask_judge, request, routed, reference)    # routed answer is A
    second, cost_2 = judge_once(ask_judge, request, reference, routed)   # routed answer is B
    verdict_1 = {"A": "better", "B": "worse", "SAME": "as_good"}.get(first)
    verdict_2 = {"B": "better", "A": "worse", "SAME": "as_good"}.get(second)
    verdict = verdict_1 if verdict_1 is not None and verdict_1 == verdict_2 else "uncertain"
    return "judge", verdict, cost_1 + cost_2


# --- The run ------------------------------------------------------------------------------------

def save(call_id, status, **fields):
    row = {"call_id": call_id, "status": status, "created_at": datetime.now().isoformat(), **fields}
    sql = (f"INSERT OR REPLACE INTO shadow_results ({', '.join(row)}) "
           f"VALUES ({', '.join('?' for _ in row)})")
    with db.connect() as conn:
        conn.execute(sql, list(row.values()))
    # One line per call, so a slow provider doesn't make the run look stuck.
    detail = fields.get("verdict") or (fields.get("reason") or "")[:80]
    print(f"  call {call_id}: {status} {detail}", flush=True)


def run(http, reference, judge, reference_endpoint, judge_endpoint, rate=0.05, max_replays=100, max_usd=1.0):
    """
    Look at every logged call not yet scored or excluded (failed ones are retried).
    Returns a summary dict. Writes only to shadow_results.
    """
    db.init_db()
    with db.connect() as conn:  # ids only: bodies are read one sampled call at a time
        ids = [row[0] for row in conn.execute(
            """SELECT c.id FROM calls c LEFT JOIN shadow_results s ON s.call_id = c.id
               WHERE s.status IS NULL OR s.status = 'failed' ORDER BY c.id""")]

    def ask_judge(prompt):
        return chat(http, judge_endpoint, {"model": judge, "temperature": 0,
                                           "messages": [{"role": "user", "content": prompt}]})

    summary = {"scored": 0, "excluded": 0, "failed": 0, "spent_usd": 0.0, "stopped": None}
    replays = 0
    for call_id in ids:
        if not in_sample(call_id, rate):
            continue
        if replays >= max_replays:
            summary["stopped"] = f"reached --max {max_replays} replays"
            break
        if summary["spent_usd"] >= max_usd:
            summary["stopped"] = f"reached --max-usd {max_usd}"
            break

        with db.connect() as conn:
            call = dict(zip(CALL_COLUMNS, conn.execute(
                f"SELECT {', '.join(CALL_COLUMNS)} FROM calls WHERE id = ?", (call_id,)).fetchone()))
        reason = exclusion_reason(call, reference)
        if reason:
            save(call_id, "excluded", reason=reason)
            summary["excluded"] += 1
            continue

        replays += 1
        body = json.loads(call["request_body"])
        payload = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        payload["model"] = reference
        cost = 0.0
        try:
            reference_answer, reference_model, cost = chat(http, reference_endpoint, payload)
            scorer, verdict, judge_cost = score(body, answer_text(call["response_body"]), reference_answer, ask_judge)
            cost += judge_cost
        except CALL_ERRORS as exc:
            save(call_id, "failed", reason=f"{type(exc).__name__}: {exc}"[:300], audit_cost_usd=cost)
            summary["failed"] += 1
            summary["spent_usd"] += cost
            if "per-day" in str(exc).lower() or "per day" in str(exc).lower():  # daily quota: the rest would fail too
                summary["stopped"] = "the provider's daily request limit is used up; run again after it resets"
                break
            continue
        save(call_id, "scored", reference_model=reference_model, reference_answer=reference_answer,
             scorer=scorer, verdict=verdict, audit_cost_usd=cost)
        summary["scored"] += 1
        summary["spent_usd"] += cost
    return summary


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description="Replay a sample of logged calls on a reference model.")
    parser.add_argument("--reference", default=os.getenv("REFERENCE_MODEL"), help="default: REFERENCE_MODEL")
    parser.add_argument("--judge", default=os.getenv("JUDGE_MODEL"), help="default: JUDGE_MODEL, else the reference")
    parser.add_argument("--rate", type=float, default=0.05, help="share of calls to sample (default 0.05)")
    parser.add_argument("--max", type=int, default=100, help="most replays in this run (default 100)")
    parser.add_argument("--max-usd", type=float, default=1.0, help="stop once replay + judge spend reaches this")
    parser.add_argument("--db", default=db.DB_PATH)
    args = parser.parse_args()

    if not args.reference:
        raise SystemExit("Set REFERENCE_MODEL in .env or pass --reference.")
    if not 0 < args.rate <= 1:
        raise SystemExit("--rate must be between 0 and 1.")
    base_url = os.getenv("ROUTER_BASE_URL", "https://openrouter.ai/api/v1")
    api_key = os.getenv("ROUTER_API_KEY")
    if not api_key:
        raise SystemExit("ROUTER_API_KEY is missing. Put it in your .env file.")

    db.DB_PATH = args.db
    reference_endpoint = (os.getenv("REFERENCE_BASE_URL", base_url), os.getenv("REFERENCE_API_KEY", api_key))
    judge_endpoint = (os.getenv("JUDGE_BASE_URL", base_url), os.getenv("JUDGE_API_KEY", api_key))
    with httpx.Client() as http:
        summary = run(http, args.reference, args.judge or args.reference, reference_endpoint, judge_endpoint,
                      args.rate, args.max, args.max_usd)

    print(f"Shadow sampling against {args.reference} (judge: {args.judge or args.reference})")
    print(f"  scored {summary['scored']}, excluded {summary['excluded']}, failed {summary['failed']} "
          f"(failed calls are retried next run)")
    print(f"  audit spend ${summary['spent_usd']:.6f}")
    if summary["stopped"]:
        print(f"  stopped early: {summary['stopped']}. Run again to continue.")
    print("Results: python scripts/report.py")


if __name__ == "__main__":
    main()
