"""
Week 0 (docs/WEEK0.md): send a few traced calls to Arize Phoenix, to see what it shows for the same
situations RouteAudit measures. Not part of RouteAudit itself.

Runs in the separate Phoenix environment (it needs arize-phoenix and openai), with `phoenix serve`
running. Uses the key and router from RouteAudit's .env. About 10 free requests.

    phoenix-env\\Scripts\\python scripts\\week0_phoenix_trace.py
    phoenix-env\\Scripts\\python scripts\\week0_phoenix_trace.py nvidia/nemotron-3.5-lightning:free   (another model)

Then open http://127.0.0.1:6006, project "routeaudit-week0", and fill in docs/WEEK0.md:
  - question 1: the two calls of session "week0-task-retry" are one task with a retry.
    Can Phoenix show the task's total cost, or cost per successful task?
  - question 2: sessions "week0-stable-prompt" and "week0-timestamp-prompt" are the same 3-turn chat;
    the second has a changing time at the start of the system prompt. Does Phoenix show cached
    tokens, and does it say WHY the cache dropped?
"""

import os
import sys
import time

import openai
from dotenv import load_dotenv
from openinference.instrumentation import using_attributes
from phoenix.otel import register

MODEL = sys.argv[1] if len(sys.argv) > 1 else "liquid/lfm-3-1.7b:free"
POLICY = "Store policy: orders ship within two business days and returns are accepted within 30 days. " * 60

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))
register(project_name="routeaudit-week0", auto_instrument=True)
client = openai.OpenAI(base_url=os.getenv("ROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                       api_key=os.environ["ROUTER_API_KEY"])


def ask(messages, session, **metadata):
    for wait in (15, 30, 60, None):
        try:
            with using_attributes(session_id=session, metadata=metadata):
                r = client.chat.completions.create(model=MODEL, messages=messages)
            break
        except openai.RateLimitError as exc:
            if "per-day" in str(exc):
                sys.exit("The daily free limit is used up. Run this again tomorrow, before the audit run.")
            if wait is None:
                sys.exit(f"{MODEL} keeps refusing (busy). Try another free model as the first argument.")
            print(f"  busy, retrying in {wait}s...")  # the model's provider is briefly overloaded
            time.sleep(wait)
    usage = r.usage
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
    print(f"  {session} {metadata}: prompt {usage.prompt_tokens}, cached {cached}")
    return r.choices[0].message.content or ""


print("1. One task, two attempts (a retry)")
ticket = [{"role": "user", "content": "Which category: billing, technical, account, shipping or refund? "
                                      "'I was charged twice this month.' Reply with one word."}]
for attempt in (1, 2):
    ask(ticket, "week0-task-retry", task_id="week0-task-1", attempt=attempt)

for name, stamp in (("week0-stable-prompt", False), ("week0-timestamp-prompt", True)):
    print(f"2. Three-turn chat: {name}")
    messages = []
    for turn, question in enumerate(["When does my order ship?", "Can I return it?", "Thanks!"], 1):
        system = (f"Current time: 12:00:0{turn}. " if stamp else "") + POLICY
        messages = [{"role": "system", "content": system}] + messages[1:] + [{"role": "user", "content": question}]
        messages.append({"role": "assistant", "content": ask(messages, name, turn=turn)})

print("Done. Open http://127.0.0.1:6006 -> project 'routeaudit-week0'.")
