"""
RouteAudit - a realistic workload for a first real finding: customer-support ticket triage.

It plays the APP. Every request goes through the RouteAudit proxy, like real traffic:
  - ticket_triage (about 80%): put a ticket in one of 5 categories. The right answer is known.
      not a category at all  -> the app notices at once and retries (attempt 2, 3)
      a valid but WRONG one  -> the app can't tell yet; it is reported later as a delayed
                                signal "ticket_misrouted", like a reopened ticket would be
  - reply_draft (about 20%): write a short reply. Open-ended, so shadow sampling needs its judge.
At the end it prints the ground-truth accuracy per model that answered, next to the spend.

Tickets are generated from templates (fixed seed, so runs repeat) and contain no emails or long
numbers, so shadow sampling never has to exclude them as sensitive.

Run it with the proxy running (README quick start):
    python scripts/workload.py --model openrouter/free --tasks 20
    python scripts/shadow.py --rate 1 --max 20
    python scripts/report.py
--max-usd stops the run once the router-reported spend reaches it (default $0.50).
"""

import argparse
import random
import time
from collections import defaultdict

import httpx

CATEGORIES = ("billing", "technical", "account", "shipping", "refund")
PRODUCTS = ("wireless headphones", "standing desk", "coffee grinder", "phone case", "smart lamp", "backpack")
PLANS = ("Basic", "Pro", "Family", "Business")

TEMPLATES = {
    "billing": [
        "I was charged twice for my {plan} subscription this month. Please fix it.",
        "My invoice shows a price higher than the {plan} plan I signed up for.",
        "Why did my card get charged again after I already paid for the {plan} plan?",
        "The tax on my last invoice looks wrong. Can someone check my billing?",
        # harder: words from other categories, but the main ask is clear
        "My order arrived fine, but the receipt charges me for express shipping I did not choose.",
        "After my refund went through I was billed a cancellation fee I never agreed to.",
    ],
    "technical": [
        "The app crashes every time I open the settings page on my phone.",
        "My {product} will not connect over Bluetooth since the last update.",
        "The website shows an error 500 when I try to check out.",
        "The {product} app keeps logging me out every few minutes.",
        "Before I ask for a refund: my {product} stopped working after the update, can you help me fix it?",
        "I can't log in because the app freezes on the login screen since the update.",
    ],
    "account": [
        "I forgot my password and the reset link never arrives.",
        "Please change the name on my account, I recently got married.",
        "How do I delete my account and all my data?",
        "Someone else may have logged into my account, I see a strange login.",
        "I can't see my order history because my account is locked after too many attempts.",
        "Please update the contact details on my account, shipping notices go to my old address.",
    ],
    "shipping": [
        "My order {order} was supposed to arrive {days} days ago and it is still not here.",
        "The tracking for order {order} has not updated in a week.",
        "Can I change the delivery address for order {order}? It has not shipped yet.",
        "My {product} arrived but the box was crushed during delivery.",
        "I don't want a refund, just tell me where my order {order} is.",
        "I paid for express delivery but order {order} is still in the warehouse after {days} days.",
    ],
    "refund": [
        "I returned the {product} {days} days ago and still have not got my money back.",
        "The {product} broke after one week, I want a refund, not a replacement.",
        "I cancelled order {order} before it shipped, when will I get my refund?",
        "Please refund my {plan} subscription, I did not mean to renew it.",
        "The {product} was delivered late and damaged, I just want my money back.",
        "I sent the {product} back last week, please confirm the money is coming back to my card.",
    ],
}

SYSTEM_TRIAGE = ("You route customer support tickets. Categories: " + ", ".join(CATEGORIES) + ". "
                 "Reply with exactly one word: the category of the ticket.")
SYSTEM_REPLY = "You are a friendly customer support agent. Write a short, polite reply in 2 or 3 sentences."


def make_tasks(n, seed=42, reply_share=0.2):
    """n tasks: (task_id, task_type, ticket text, correct category)."""
    rng = random.Random(seed)
    tasks = []
    for i in range(n):
        category = rng.choice(CATEGORIES)
        ticket = rng.choice(TEMPLATES[category]).format(
            plan=rng.choice(PLANS), product=rng.choice(PRODUCTS),
            order=f"A-{rng.randint(1000, 9999)}", days=rng.randint(3, 21))
        task_type = "reply_draft" if rng.random() < reply_share else "ticket_triage"
        tasks.append((f"wl-{seed}-{i}", task_type, ticket, category))
    return tasks


def parse_category(answer):
    """The category the model picked, or None if it didn't answer with one."""
    words = (answer or "").strip().lower().replace(".", " ").replace(":", " ").split()
    return words[0] if words and words[0] in CATEGORIES else None


def is_daily_limit(text) -> bool:
    """A per-day quota (e.g. OpenRouter's free-models-per-day), as opposed to a short per-minute limit."""
    return "per-day" in (text or "").lower() or "per day" in (text or "").lower()


def run(http, proxy_url, model, tasks, max_usd=0.5, max_attempts=3, sleep=time.sleep):
    """Send every task through the proxy, like an app would. Returns a summary dict."""
    stats = defaultdict(lambda: {"triage": 0, "correct": 0, "misrouted": 0, "unparseable": 0, "replies": 0})
    summary = {"tasks": 0, "calls": 0, "failed_tasks": 0, "spent_usd": 0.0, "stopped": None, "by_model": stats}

    for task_id, task_type, ticket, category in tasks:
        if summary["spent_usd"] >= max_usd:
            summary["stopped"] = f"reached --max-usd {max_usd}"
            break
        system = SYSTEM_TRIAGE if task_type == "ticket_triage" else SYSTEM_REPLY
        outcome = "failed"
        for attempt in range(1, max_attempts + 1):
            r = http.post(f"{proxy_url}/v1/chat/completions",
                          headers={"x-task-id": task_id, "x-task-type": task_type, "x-attempt": str(attempt),
                                   "x-session-id": f"{task_id}-a{attempt}"},
                          json={"model": model, "messages": [{"role": "system", "content": system},
                                                             {"role": "user", "content": ticket}]},
                          timeout=120)
            summary["calls"] += 1
            if r.status_code == 429:
                if is_daily_limit(r.text):  # retrying today can't help: stop, leave this task unfinished
                    summary["stopped"] = "the router's daily request limit is used up; run again after it resets"
                    return summary
                sleep(2 ** attempt)  # a short rate limit: wait, then retry as the next attempt
                continue
            if r.status_code != 200:
                continue
            data = r.json()
            summary["spent_usd"] += (data.get("usage") or {}).get("cost") or 0.0
            answer = data["choices"][0]["message"].get("content") or ""
            model_used = data.get("model") or "UNKNOWN"
            if task_type == "reply_draft":
                if answer.strip():
                    stats[model_used]["replies"] += 1
                    outcome = "success"
                    break
                continue
            picked = parse_category(answer)
            if picked is None:  # the app notices at once: retry
                stats[model_used]["unparseable"] += 1
                continue
            stats[model_used]["triage"] += 1
            if picked == category:
                stats[model_used]["correct"] += 1
            else:  # the app can't tell yet; it is found out later
                stats[model_used]["misrouted"] += 1
                http.post(f"{proxy_url}/routeaudit/tasks/{task_id}/signal", json={"signal": "ticket_misrouted"})
            outcome = "success"
            break
        summary["tasks"] += 1  # only finished tasks count, so the printed --offset never skips one
        summary["failed_tasks"] += outcome == "failed"
        http.post(f"{proxy_url}/routeaudit/tasks/{task_id}/outcome", json={"outcome": outcome})
    return summary


def main():
    parser = argparse.ArgumentParser(description="Run the ticket-triage workload through the RouteAudit proxy.")
    parser.add_argument("--model", default="openrouter/free", help="what the app asks for (e.g. a router alias)")
    parser.add_argument("--tasks", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42, help="change it for a fresh set of tickets")
    parser.add_argument("--reply-share", type=float, default=0.2,
                        help="share of tasks that are reply drafts; 1 = replies only (use a new --seed for new ticket ids)")
    parser.add_argument("--offset", type=int, default=0,
                        help="skip the first N tickets, to continue a run on another day (same seed)")
    parser.add_argument("--max-usd", type=float, default=0.5, help="stop once router-reported spend reaches this")
    parser.add_argument("--proxy", default="http://localhost:8001")
    args = parser.parse_args()

    with httpx.Client() as http:
        try:
            http.get(f"{args.proxy}/health", timeout=5).raise_for_status()
        except httpx.HTTPError:
            raise SystemExit(f"The RouteAudit proxy is not running at {args.proxy}. Start it first (README quick start).")
        # same seed and share -> same tickets, same ids
        tasks = make_tasks(args.offset + args.tasks, args.seed, args.reply_share)[args.offset:]
        summary = run(http, args.proxy, args.model, tasks, args.max_usd)

    print(f"Sent {summary['tasks']} tasks ({summary['calls']} calls) asking for {args.model}; "
          f"{summary['failed_tasks']} task(s) failed after retries. Router-reported spend ${summary['spent_usd']:.4f}")
    if summary["stopped"]:
        print(f"Stopped early: {summary['stopped']}")
    print("Ground truth by the model that answered (the router's choice):")
    for model, s in sorted(summary["by_model"].items()):
        accuracy = f"{s['correct'] / s['triage']:.0%}" if s["triage"] else "n/a"
        print(f"  {model}: triage {s['correct']}/{s['triage']} correct ({accuracy}), {s['misrouted']} misrouted, "
              f"{s['unparseable']} unusable answer(s) retried, {s['replies']} replies drafted")
    print(f"To continue another day: --offset {args.offset + summary['tasks']} "
          f"(same --seed {args.seed} --reply-share {args.reply_share:g})")
    print("Next: python scripts/shadow.py   then   python scripts/report.py")


if __name__ == "__main__":
    main()
