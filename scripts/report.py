"""
RouteAudit - one-screen report across the whole database.

Checks every session for cache breaks (using Maaz's rule) and prints totals,
plus a breakdown of which model switches caused the most waste.

Run it from inside the routeaudit/ folder:
    python scripts/report.py
"""

import sqlite3
from collections import defaultdict

from pricing import get_price

DB_PATH = "routeaudit.db"


def find_cache_breaks(turns):
    """
    turns = list of (model_used, cached_tokens) for one session, oldest first.
    Returns a list of breaks: (turn_number, prev_model, model, tokens_lost, extra_cost).

    Rule (written by Maaz): the model is different from the previous turn
    AND cached tokens dropped -> cache break.
    """
    breaks = []
    for i in range(1, len(turns)):
        prev_model, prev_cached = turns[i - 1]
        model, cached = turns[i]
        prev_cached = prev_cached or 0
        cached = cached or 0

        if prev_model != model and cached < prev_cached:
            tokens_lost = prev_cached - cached
            price = get_price(model)
            extra_cost = tokens_lost * (price["prompt"] - price["cache_read"])
            breaks.append((i + 1, prev_model, model, tokens_lost, extra_cost))
    return breaks


def session_cache_breaks(conn):
    """{session_id: find_cache_breaks(...)} for every session, using only successful calls, oldest first."""
    result = {}
    for (session_id,) in conn.execute(
        "SELECT DISTINCT session_id FROM calls WHERE session_id IS NOT NULL"
    ).fetchall():
        turns = conn.execute(
            """
            SELECT model_used, cached_tokens FROM calls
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


def main():
    conn = sqlite3.connect(DB_PATH)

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
        for _turn, prev_model, model, tokens_lost, extra_cost in breaks:
            total_breaks += 1
            total_tokens_lost += tokens_lost
            total_extra_cost += extra_cost
            switch = by_switch[(prev_model, model)]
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
        print("  WORST MODEL SWITCHES (by extra cost)")
        ranked = sorted(by_switch.items(), key=lambda item: item[1]["cost"], reverse=True)
        for (prev_model, model), s in ranked:
            print(f"  {prev_model} -> {model}")
            print(f"      {s['count']} break(s), {s['tokens']} tokens lost, ${s['cost']:.6f} extra")

    print_task_costs(task_costs(conn))
    print(line)


if __name__ == "__main__":
    main()