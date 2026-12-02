"""
Judge vs human check (scripts/judge_agreement.py). Temp database; the "human" is simulated.

Run it:   python -m pytest tests
"""

import csv
import json
import os
import sqlite3
import subprocess
import sys

import judge_agreement as ja
import pytest
import shadow

from proxy import db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init_db()
    return sqlite3.connect(db.DB_PATH)


def add_pair(verdict, scorer="judge", question="Explain caching", routed="routed answer"):
    db.save_call({"timestamp": "2026-12-02", "router": "test", "status_code": 200,
                  "request_body": json.dumps({"messages": [{"role": "user", "content": question}]}),
                  "response_body": json.dumps({"choices": [{"message": {"content": routed}}]})})
    with db.connect() as c:
        call_id = c.execute("SELECT MAX(id) FROM calls").fetchone()[0]
    shadow.save(call_id, "scored", scorer=scorer, verdict=verdict, reference_answer="reference answer")
    return call_id


def pick_for(call_id, verdict):
    """What a person would write in your_pick to mean this verdict for the routed answer."""
    if verdict == "as_good":
        return "SAME"
    routed_side = "A" if ja.routed_is_a(call_id) else "B"
    other = "B" if routed_side == "A" else "A"
    return routed_side if verdict == "better" else other


def label(path, human):
    """Fill your_pick with human[call_id] (a verdict) or a raw string."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        want = human[int(row["call_id"])]
        row["your_pick"] = pick_for(int(row["call_id"]), want) if want in ja.VERDICTS else want
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, ja.FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_export_is_blind_and_only_judged_pairs(conn, tmp_path):
    judged = {add_pair(v) for v in ["better", "worse", "as_good", "uncertain"] * 10}
    add_pair("as_good", scorer="exact_match")                       # no judge involved: not exported
    path = tmp_path / "sample.csv"
    assert ja.export_sample(conn, 100, path) == 40
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert set(rows[0]) == set(ja.FIELDS)                           # no verdict column to peek at
    assert {int(r["call_id"]) for r in rows} == judged
    sides = {ja.routed_is_a(int(r["call_id"])) for r in rows}
    assert sides == {True, False}                                   # the routed answer moves between A and B
    for r in rows:
        routed_col = "answer_a" if ja.routed_is_a(int(r["call_id"])) else "answer_b"
        assert r[routed_col] == "routed answer"


def test_perfect_human_agreement(conn, tmp_path):
    verdicts = {add_pair(v): v for v in ["better", "worse", "as_good"] * 10}
    path = tmp_path / "sample.csv"
    ja.export_sample(conn, 100, path)
    label(path, verdicts)
    r = ja.score_labels(conn, path)
    assert (r["compared"], r["agree"], r["agreement"], r["kappa"]) == (30, 30, 1.0, 1.0)


def test_known_disagreements_are_counted_exactly(conn, tmp_path):
    verdicts = {add_pair(v): v for v in ["better", "worse"] * 20}
    human = dict(verdicts)
    for call_id in list(human)[:8]:                                 # the person disagrees on 8 of 40
        human[call_id] = "worse" if human[call_id] == "better" else "better"
    path = tmp_path / "sample.csv"
    ja.export_sample(conn, 100, path)
    label(path, human)
    r = ja.score_labels(conn, path)
    assert (r["compared"], r["agree"]) == (40, 32)
    assert r["kappa"] == pytest.approx(ja.cohen_kappa([(verdicts[c], human[c]) for c in verdicts]))
    assert r["low"] < 0.8 < r["high"]


def test_uncertain_and_unreadable_rows(conn, tmp_path):
    unsure = [add_pair("uncertain") for _ in range(4)]
    sure = add_pair("better")
    path = tmp_path / "sample.csv"
    ja.export_sample(conn, 100, path)
    label(path, {unsure[0]: "better", unsure[1]: "worse", unsure[2]: "as_good", unsure[3]: "dunno", sure: "better"})
    r = ja.score_labels(conn, path)
    assert r["unreadable"] == 1 and r["compared"] == 1
    assert (r["judge_uncertain"], r["human_decided_where_judge_uncertain"]) == (3, 2)


def test_cohen_kappa_textbook_example():
    # 50 items, two raters: agree 20 + 15, disagree 5 + 10 -> observed 0.70, chance 0.50, kappa 0.40
    pairs = ([("better", "better")] * 20 + [("better", "worse")] * 5
             + [("worse", "better")] * 10 + [("worse", "worse")] * 15)
    assert ja.cohen_kappa(pairs) == pytest.approx(0.40)


def test_command_line_export_and_score(conn, tmp_path):
    verdicts = {add_pair(v): v for v in ["better", "worse", "as_good"] * 4}
    path = tmp_path / "judge_sample.csv"
    script = os.path.join(ROOT, "scripts", "judge_agreement.py")
    run = lambda *a: subprocess.run([sys.executable, script, "--db", db.DB_PATH, *a],  # noqa: E731
                                    capture_output=True, text=True, cwd=ROOT)
    out = run("export", "--n", "50", "--out", str(path))
    assert out.returncode == 0 and "Wrote 12 pairs" in out.stdout
    label(path, verdicts)
    out = run("score", str(path))
    assert out.returncode == 0 and "agreed with you on 12 of 12 (100%" in out.stdout
