"""
RouteAudit - one-screen report across the whole database.

Checks every session for cache breaks (model switches and prompt edits) and prints
totals, plus which breaks caused the most waste; cost per task; shadow-sampling quality.

Run it from inside the routeaudit/ folder:
    python scripts/report.py
"""

import json
import math
import os
import sqlite3
from collections import defaultdict

from dotenv import load_dotenv
from pricing import get_price

DB_PATH = "routeaudit.db"


def prompt_change(prev_body, body):
    """
    What part of the previous request this one EDITED (not just appended to), or None.
    The cache matches from the start of the prompt up to the first change, so an edit
    anywhere before the end throws away everything after it (problem doc 1.4d).
    """
    try:
        prev, cur = json.loads(prev_body or "{}"), json.loads(body or "{}")
    except ValueError:
        return None
    if not isinstance(prev, dict) or not isinstance(cur, dict):
        return None
    if prev.get("tools") != cur.get("tools"):
        return "tool list changed"
    prev_messages, messages = prev.get("messages") or [], cur.get("messages") or []
    for i, (a, b) in enumerate(zip(prev_messages, messages)):
        if a != b:
            is_system = i == 0 and isinstance(a, dict) and a.get("role") == "system"
            return "system prompt changed" if is_system else f"message {i + 1} changed"
    if len(messages) < len(prev_messages):
        return "earlier messages removed"
    return None


def find_cache_breaks(turns):
    """
    turns = list of (model_used, cached_tokens, prompt_tokens, request_body) for one session, oldest first.
    Returns a list of breaks: (turn_number, prev_model, model, tokens_lost, extra_cost, cause).

    Two rules, both OBSERVED (the change and the loss happen together), not confirmed by a test:
    - model switch (written by Maaz): the model differs from the previous turn AND cached tokens
      dropped. Loss = previous cached - current cached (a lower bound).
    - prompt change: same model, but an earlier part of the prompt was edited. Loss = up to the
      previous prompt's size - current cached (an upper bound: cache blocks round down).
    """
    breaks = []
    for i in range(1, len(turns)):
        prev_model, prev_cached, prev_prompt, prev_body = turns[i - 1]
        model, cached, _prompt, body = turns[i]
        prev_cached, cached = prev_cached or 0, cached or 0

        if prev_model != model:
            tokens_lost, cause = (prev_cached - cached, "model switch") if cached < prev_cached else (0, None)
        else:
            cause = prompt_change(prev_body, body)
            tokens_lost = max((prev_prompt or 0) - cached, 0) if cause else 0
        if tokens_lost > 0:
            price = get_price(model)
            extra_cost = tokens_lost * (price["prompt"] - price["cache_read"])
            breaks.append((i + 1, prev_model, model, tokens_lost, extra_cost, cause))
    return breaks


def session_cache_breaks(conn):
    """{session_id: find_cache_breaks(...)} for every session, using only successful calls, oldest first."""
    result = {}
    for (session_id,) in conn.execute(
        "SELECT DISTINCT session_id FROM calls WHERE session_id IS NOT NULL"
    ).fetchall():
        turns = conn.execute(
            """
            SELECT model_used, cached_tokens, prompt_tokens, request_body FROM calls
            WHERE session_id = ? AND status_code = 200
            ORDER BY id ASC
            """,
            (session_id,),
        ).fetchall()
        result[session_id] = find_cache_breaks(turns)
    return result


def task_costs(conn):
    """
    Cost per task, three ways (problem doc 2.2b). Only calls sent with an x-task-id count.

    Every call of a task counts (retries and failed calls included). The ratios use only
    TERMINAL tasks (success / failed / abandoned): an open task hasn't finished spending yet,
    so it is reported on its own line instead.
    Attempts in a task = distinct x-attempt values, or 1 if the app sent none.
    Returns None if the database has no task columns yet (start the proxy once to add them).
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
    if "task_id" not in columns:
        return None

    rows = conn.execute(
        """
        SELECT c.task_id,
               SUM(COALESCE(c.cost_usd, 0)),
               SUM(c.cost_usd IS NULL),
               MAX(COUNT(DISTINCT c.attempt), 1),
               COALESCE(o.outcome, 'open')
        FROM calls c LEFT JOIN task_outcomes o ON o.task_id = c.task_id
        WHERE c.task_id IS NOT NULL
        GROUP BY c.task_id
        """
    ).fetchall()

    counts = {"success": 0, "failed": 0, "abandoned": 0, "open": 0}
    spend = {"terminal": 0.0, "open": 0.0}
    attempts = unpriced_calls = 0
    for _task_id, task_spend, task_unpriced, task_attempts, outcome in rows:
        counts[outcome] += 1
        unpriced_calls += task_unpriced
        if outcome == "open":
            spend["open"] += task_spend
        else:
            spend["terminal"] += task_spend
            attempts += task_attempts

    terminal = counts["success"] + counts["failed"] + counts["abandoned"]

    def ratio(a, b):
        return a / b if b else None  # None = no data, never a fake 0

    return {
        "counts": counts,
        "terminal_tasks": terminal,
        "terminal_spend": spend["terminal"],
        "open_spend": spend["open"],
        "attempts": attempts,
        "unpriced_calls": unpriced_calls,
        "cost_per_attempt": ratio(spend["terminal"], attempts),
        "cost_per_terminal_task": ratio(spend["terminal"], terminal),
        "cost_per_successful_task": ratio(spend["terminal"], counts["success"]),
        "success_rate": ratio(counts["success"], terminal),
        "failure_rate": ratio(counts["failed"], terminal),
        "abandon_rate": ratio(counts["abandoned"], terminal),
        "untracked_calls": conn.execute("SELECT COUNT(*) FROM calls WHERE task_id IS NULL").fetchone()[0],
    }


def print_task_costs(t):
    print()
    print("  COST PER TASK  (calls sent with x-task-id)")
    if t is None:
        print("  No task columns in this database yet. Start the proxy once to add them.")
        return
    money = lambda v: "n/a" if v is None else f"${v:.6f}"  # noqa: E731
    pct = lambda v: "n/a" if v is None else f"{v:.0%}"  # noqa: E731
    c = t["counts"]
    print(f"  Terminal tasks          {t['terminal_tasks']}   "
          f"(success {c['success']}, failed {c['failed']}, abandoned {c['abandoned']})")
    print(f"  Rates                   success {pct(t['success_rate'])}, "
          f"failed {pct(t['failure_rate'])}, abandoned {pct(t['abandon_rate'])}")
    print(f"  Spend (terminal tasks)  {money(t['terminal_spend'])}   over {t['attempts']} attempt(s)")
    print(f"  Cost per attempt        {money(t['cost_per_attempt'])}")
    print(f"  Cost per terminal task  {money(t['cost_per_terminal_task'])}")
    print(f"  Cost per successful task {money(t['cost_per_successful_task'])}")
    print(f"  Open tasks (no outcome) {c['open']}   spend {money(t['open_spend'])}, not in ratios")
    if t["unpriced_calls"]:
        print(f"  Calls with no reported cost  {t['unpriced_calls']}   (counted as $0, so spend is a lower bound)")
    print(f"  Calls without a task id {t['untracked_calls']}   (measured one by one, not in this section)")


def wilson(k, n, z=1.96):
    """95% Wilson score interval for k successes out of n. Honest at small n, unlike k/n +- error."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def safe_to_route(good, decided, uncertain, enough_data, tolerance):
    """
    Problem doc feature 5. "safe" / "risky" / "unknown" for routing this task type to this model,
    against a tolerance chosen in advance (as-good rate must be at least 1 - tolerance).
    Conservative both ways, so "uncertain" verdicts can never tip the call:
      safe:  even counting every uncertain verdict as worse, the interval's LOW end clears the bar
      risky: even ignoring uncertain verdicts, the interval's HIGH end is below the bar
    """
    bar = 1 - tolerance
    if not enough_data:
        return "unknown"
    if wilson(good, decided + uncertain)[0] >= bar:
        return "safe"
    if wilson(good, decided)[1] < bar:
        return "risky"
    return "unknown"


def shadow_quality(conn, min_n=30, tolerance=0.05):
    """
    Shadow sampling results (scripts/shadow.py), per task type and model actually used.
    As-good rate = (as_good + better) / decided verdicts; "uncertain" ones are counted apart.
    Fewer than min_n decided verdicts -> no rate, just "unknown". None if shadow.py never ran.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "shadow_results" not in tables:
        return None

    coverage = {"calls": conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], "excluded": {}}
    for status, reason, count in conn.execute(
            "SELECT status, reason, COUNT(*) FROM shadow_results GROUP BY status, reason"):
        if status == "excluded":
            coverage["excluded"][reason] = count
        else:
            coverage[status] = coverage.get(status, 0) + count
    coverage["audit_spend"] = conn.execute(
        "SELECT COALESCE(SUM(audit_cost_usd), 0) FROM shadow_results").fetchone()[0]

    groups = defaultdict(lambda: {"as_good": 0, "better": 0, "worse": 0, "uncertain": 0})
    for task_type, model, verdict, count in conn.execute(
        """SELECT COALESCE(c.task_type, '(no task type)'), COALESCE(c.model_used, 'UNKNOWN'), s.verdict, COUNT(*)
           FROM shadow_results s JOIN calls c ON c.id = s.call_id
           WHERE s.status = 'scored' GROUP BY 1, 2, 3"""):
        groups[(task_type, model)][verdict] += count

    results = []
    for (task_type, model), v in sorted(groups.items()):
        decided = v["as_good"] + v["better"] + v["worse"]
        good = v["as_good"] + v["better"]
        low, high = wilson(good, decided)
        results.append({
            "task_type": task_type, "model": model, "decided": decided, "uncertain": v["uncertain"],
            "worse": v["worse"], "as_good_rate": good / decided if decided else None,
            "low": low, "high": high, "enough_data": decided >= min_n,
            "safety": safe_to_route(good, decided, v["uncertain"], decided >= min_n, tolerance),
        })
    return {"coverage": coverage, "groups": results, "min_n": min_n, "tolerance": tolerance}


def print_shadow_quality(q):
    print()
    print("  QUALITY  (shadow sampling: routed answer vs reference model, same request)")
    if q is None:
        print("  No shadow results yet. Run: python scripts/shadow.py")
        return
    c = q["coverage"]
    excluded = ", ".join(f"{reason} {n}" for reason, n in sorted(c["excluded"].items())) or "none"
    print(f"  Evaluated               {c.get('scored', 0)} of {c['calls']} logged calls")
    print(f"  Excluded from replay    {sum(c['excluded'].values())}   ({excluded})")
    if c.get("failed"):
        print(f"  Replay failed           {c['failed']}   (retried on the next run)")
    print(f"  Audit spend             ${c['audit_spend']:.6f}   (replay + judge, not in app spend)")
    advice = {"safe": "SAFE to route here", "risky": "RISKY: pin this task type to a stronger model",
              "unknown": "UNKNOWN: not enough evidence either way"}
    for g in q["groups"]:
        print(f"  {g['task_type']} | {g['model']}")
        if not g["enough_data"]:
            print(f"      unknown: {g['decided']} verdict(s), need {q['min_n']} for a rate "
                  f"({g['worse']} worse, {g['uncertain']} uncertain)")
        else:
            print(f"      as good as reference {g['as_good_rate']:.0%}  (95% CI {g['low']:.0%} to {g['high']:.0%}, "
                  f"n={g['decided']}, {g['worse']} worse, {g['uncertain']} uncertain)")
        print(f"      {advice[g['safety']]}")
    print(f"  Safe means the 95% CI stays at or above {1 - q['tolerance']:.0%} as good "
          f"(SAFE_TOLERANCE={q['tolerance']}, set before looking at results).")
    print("  The reference model is a baseline, not the truth. Single-step replays; see docs/ARCHITECTURE.md.")


def delayed_signals(conn, min_n=30):
    """
    Problem doc feature 4: later outcomes (reopened tickets, reverted commits) per task type and
    the model that gave the task's final answer (its last successful call). Rate = tasks with at
    least one bad signal / tasks. OBSERVATIONAL: the router chose which tasks each model got.
    None if the app never reported a signal.
    """
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "task_signals" not in tables or not conn.execute("SELECT 1 FROM task_signals LIMIT 1").fetchone():
        return None

    groups = []
    for task_type, model, tasks, bad_tasks in conn.execute(
        """WITH final AS (SELECT task_id, MAX(id) AS id FROM calls
                          WHERE task_id IS NOT NULL AND status_code = 200 GROUP BY task_id)
           SELECT COALESCE(c.task_type, '(no task type)'), COALESCE(c.model_used, 'UNKNOWN'), COUNT(*),
                  SUM(EXISTS (SELECT 1 FROM task_signals s WHERE s.task_id = c.task_id AND s.bad = 1))
           FROM final JOIN calls c ON c.id = final.id GROUP BY 1, 2 ORDER BY 1, 2"""):
        low, high = wilson(bad_tasks, tasks)
        groups.append({"task_type": task_type, "model": model, "tasks": tasks, "bad_tasks": bad_tasks,
                       "rate": bad_tasks / tasks, "low": low, "high": high, "enough_data": tasks >= min_n})
    signals = conn.execute(
        "SELECT signal, bad, COUNT(*) FROM task_signals GROUP BY signal, bad ORDER BY 3 DESC").fetchall()
    return {"groups": groups, "signals": signals, "min_n": min_n}


def print_delayed_signals(d):
    print()
    print("  DELAYED SIGNALS  (what happened to tasks later, by the model that gave the final answer)")
    if d is None:
        print("  None reported yet. POST /routeaudit/tasks/<task id>/signal, see README.")
        return
    print("  Reported: " + ", ".join(f"{name} {n}" + ("" if bad else " (good)") for name, bad, n in d["signals"]))
    for g in d["groups"]:
        print(f"  {g['task_type']} | {g['model']}")
        if not g["enough_data"]:
            print(f"      unknown: {g['tasks']} task(s), need {d['min_n']} ({g['bad_tasks']} with a bad signal)")
        else:
            print(f"      bad signal on {g['rate']:.0%} of {g['tasks']} tasks  (95% CI {g['low']:.0%} to {g['high']:.0%})")
    print("  Observational: the router chose which tasks each model got (easy ones tend to go cheap),")
    print("  so a gap between models is a lead to check with shadow sampling, not proof routing caused it.")
    print("  Recent tasks may not have had time to get their signals yet.")


def main():
    load_dotenv()  # SAFE_TOLERANCE
    conn = sqlite3.connect(DB_PATH)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'calls'").fetchone():
        print("No calls logged yet. Start the proxy and send a request through it first (README quick start).")
        return

    # --- Overall numbers -------------------------------------------------------
    total_calls, failed_calls, total_cost = conn.execute(
        """
        SELECT COUNT(*),
               SUM(CASE WHEN status_code != 200 THEN 1 ELSE 0 END),
               SUM(COALESCE(cost_usd, 0))
        FROM calls
        """
    ).fetchone()

    # Usage sanity check: reasoning tokens are part of completion tokens,
    # so reasoning > completion is impossible -> the reported numbers don't add up.
    impossible = conn.execute(
        "SELECT COUNT(*) FROM calls WHERE reasoning_tokens > completion_tokens"
    ).fetchone()[0]

    if not total_calls:
        print("No calls in the database yet. Run scripts/test_call.py or multi_turn.py first.")
        return

    breaks_by_session = session_cache_breaks(conn)
    session_ids = list(breaks_by_session)

    # --- Cache breaks across every session ------------------------------------
    sessions_with_breaks = 0
    total_breaks = 0
    total_tokens_lost = 0
    total_extra_cost = 0.0
    by_switch = defaultdict(lambda: {"count": 0, "tokens": 0, "cost": 0.0})

    for breaks in breaks_by_session.values():
        if breaks:
            sessions_with_breaks += 1
        for _turn, prev_model, model, tokens_lost, extra_cost, cause in breaks:
            total_breaks += 1
            total_tokens_lost += tokens_lost
            total_extra_cost += extra_cost
            switch = by_switch[(prev_model, model, cause)]
            switch["count"] += 1
            switch["tokens"] += tokens_lost
            switch["cost"] += extra_cost

    # --- Print the report ------------------------------------------------------
    line = "=" * 64
    print(line)
    print("  ROUTEAUDIT REPORT")
    print(line)
    print(f"  Calls logged            {total_calls}")
    print(f"  Failed calls            {failed_calls or 0}")
    print(f"  Impossible usage rows   {impossible}   (reasoning > completion)")
    print(f"  Reported spend          ${total_cost or 0:.6f}")
    print(f"  Conversations           {len(session_ids)}")
    print()
    print("  CACHE BREAKS")
    print(f"  Sessions with a break   {sessions_with_breaks} of {len(session_ids)}")
    print(f"  Total cache breaks      {total_breaks}")
    print(f"  Cached tokens lost      {total_tokens_lost}")
    print(f"  Extra cost              ${total_extra_cost:.6f}")

    if by_switch:
        print()
        print("  WORST CACHE BREAKS (by extra cost; observed together, not confirmed by a test)")
        ranked = sorted(by_switch.items(), key=lambda item: item[1]["cost"], reverse=True)
        for (prev_model, model, cause), s in ranked:
            if cause == "model switch":
                print(f"  model switch: {prev_model} -> {model}")
                print(f"      {s['count']} break(s), {s['tokens']} tokens lost, ${s['cost']:.6f} extra")
            else:
                print(f"  {cause} ({model})")
                print(f"      {s['count']} break(s), up to {s['tokens']} tokens lost, up to ${s['cost']:.6f} extra")

    print_task_costs(task_costs(conn))
    print_shadow_quality(shadow_quality(conn, tolerance=float(os.getenv("SAFE_TOLERANCE", "0.05"))))
    print_delayed_signals(delayed_signals(conn))
    print(line)


if __name__ == "__main__":
    main()