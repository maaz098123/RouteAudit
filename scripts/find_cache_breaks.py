"""
RouteAudit - cache breaks in ONE conversation, with their estimated cost.
Uses the same rules as report.py (model switches and prompt edits), so the two always agree.

Run it from the project folder:
    python scripts/find_cache_breaks.py <session_id>
"""

import sqlite3
import sys

from report import DB_PATH, session_cache_breaks

if len(sys.argv) < 2:
    raise SystemExit("Usage: python scripts/find_cache_breaks.py <session_id>")

session_id = sys.argv[1]
breaks = session_cache_breaks(sqlite3.connect(DB_PATH)).get(session_id)
if breaks is None:
    print(f"No calls found for session '{session_id}'.")
elif not breaks:
    print(f"No cache breaks in session '{session_id}'.")
for turn, prev_model, model, tokens_lost, extra_cost, cause in breaks or []:
    what = f"{prev_model} -> {model}" if cause == "model switch" else f"{cause} ({model})"
    print(f"CACHE BREAK at turn {turn}: {what}, lost {tokens_lost} cached tokens = ${extra_cost:.6f} extra")
