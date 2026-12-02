"""
RouteAudit - does the judge model agree with a person? (problem doc 2.5)

Shadow sampling uses a judge model when no exact check applies. Before trusting its verdicts,
check them against a human on a sample:

  export   writes judged pairs to a CSV for a PERSON to label. The two answers are in a different
           order on each row, and the judge's verdict is not in the file, so neither can sway you.
  score    reads the labelled CSV and reports how often you and the judge agree, with a 95%
           interval, and Cohen's kappa (agreement beyond what chance alone would give).

Run it from the project folder:
    python scripts/judge_agreement.py export --n 50 --out judge_sample.csv
    (open judge_sample.csv, put A, B or SAME in the "your_pick" column for each row, save it)
    python scripts/judge_agreement.py score judge_sample.csv

The CSV holds real prompts and answers from your traffic. It is git-ignored (judge_sample*.csv);
don't share it.
"""

import argparse
import csv
import hashlib
import json
import random
import sqlite3
import sys

from report import DB_PATH, wilson
from shadow import answer_text, message_text

FIELDS = ["call_id", "request", "answer_a", "answer_b", "your_pick"]
VERDICTS = ("better", "as_good", "worse")  # from the routed answer's point of view


def routed_is_a(call_id) -> bool:
    """Which side the routed answer is on, fixed per call so export and score agree without a key file."""
    return hashlib.sha256(f"routeaudit-judge:{call_id}".encode()).digest()[0] % 2 == 0


def human_verdict(call_id, pick):
    """A person's A / B / SAME as better / as_good / worse for the routed answer, or None if unreadable."""
    pick = (pick or "").strip().upper()
    if pick == "SAME":
        return "as_good"
    if pick not in ("A", "B"):
        return None
    return "better" if (pick == "A") == routed_is_a(call_id) else "worse"


def cohen_kappa(pairs):
    """Agreement between two raters beyond chance: 1 = perfect, 0 = no better than chance."""
    n = len(pairs)
    observed = sum(a == b for a, b in pairs) / n
    expected = sum((sum(a == c for a, _ in pairs) / n) * (sum(b == c for _, b in pairs) / n) for c in VERDICTS)
    return 1.0 if expected == 1 else (observed - expected) / (1 - expected)


def export_sample(conn, n, path, seed=0):
    """Write up to n judged pairs to path. Returns how many were written."""
    rows = conn.execute(
        """SELECT s.call_id, c.request_body, c.response_body, s.reference_answer
           FROM shadow_results s JOIN calls c ON c.id = s.call_id
           WHERE s.status = 'scored' AND s.scorer = 'judge' ORDER BY s.call_id""").fetchall()
    rows = random.Random(seed).sample(rows, min(n, len(rows)))
    with open(path, "w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig so Excel shows it correctly
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        for call_id, request_body, response_body, reference in sorted(rows):
            body = json.loads(request_body)
            routed = answer_text(response_body)
            a, b = (routed, reference) if routed_is_a(call_id) else (reference, routed)
            request = "\n".join(f"{m.get('role')}: {message_text(m)}" for m in body["messages"] if isinstance(m, dict))
            writer.writerow({"call_id": call_id, "request": request, "answer_a": a, "answer_b": b, "your_pick": ""})
    return len(rows)


def score_labels(conn, path):
    """Compare a labelled CSV with the judge's verdicts."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    judged = dict(conn.execute("SELECT call_id, verdict FROM shadow_results WHERE scorer = 'judge'").fetchall())
    pairs, unreadable, judge_unsure, human_decided_unsure = [], 0, 0, 0
    for row in rows:
        call_id = int(row["call_id"])
        human = human_verdict(call_id, row.get("your_pick"))
        if human is None or call_id not in judged:
            unreadable += 1
            continue
        if judged[call_id] == "uncertain":
            judge_unsure += 1
            human_decided_unsure += human != "as_good"
            continue
        pairs.append((judged[call_id], human))
    agree = sum(a == b for a, b in pairs)
    low, high = wilson(agree, len(pairs))
    return {"labelled": len(rows) - unreadable, "unreadable": unreadable, "compared": len(pairs),
            "agree": agree, "agreement": agree / len(pairs) if pairs else None, "low": low, "high": high,
            "kappa": cohen_kappa(pairs) if pairs else None,
            "judge_uncertain": judge_unsure, "human_decided_where_judge_uncertain": human_decided_unsure}


def main():
    parser = argparse.ArgumentParser(description="Check the judge model against a person's labels.")
    parser.add_argument("--db", default=DB_PATH)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="write a sample of judged pairs to label")
    export.add_argument("--n", type=int, default=50)
    export.add_argument("--out", default="judge_sample.csv")
    score = commands.add_parser("score", help="compare your labels with the judge")
    score.add_argument("file")
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'shadow_results'").fetchone():
        sys.exit("No shadow results yet. Run scripts/shadow.py first.")

    if args.command == "export":
        written = export_sample(conn, args.n, args.out)
        if not written:
            sys.exit("No judged pairs yet: every scored call was decided by an exact check.")
        print(f"Wrote {written} pairs to {args.out}. Put A, B or SAME in the your_pick column, save, then run:")
        print(f"    python scripts/judge_agreement.py score {args.out}")
        print("The file holds real prompts and answers from your traffic: don't share it.")
        return

    r = score_labels(conn, args.file)
    print(f"Labelled pairs: {r['labelled']}" + (f"  ({r['unreadable']} rows skipped: no or unreadable pick)"
                                                if r["unreadable"] else ""))
    if r["compared"]:
        print(f"Judge agreed with you on {r['agree']} of {r['compared']} ({r['agreement']:.0%}, "
              f"95% CI {r['low']:.0%} to {r['high']:.0%}); Cohen's kappa {r['kappa']:.2f}")
        print("Rule of thumb: kappa above 0.6 is substantial agreement; below 0.4, don't rely on the judge's verdicts.")
    if r["judge_uncertain"]:
        print(f"The judge was uncertain on {r['judge_uncertain']}; you saw a clear winner in "
              f"{r['human_decided_where_judge_uncertain']} of them.")


if __name__ == "__main__":
    main()
