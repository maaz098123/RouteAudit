"""
Cost per task, three ways. Uses a temp DB, so routeaudit.db is untouched.

Run it:   python -m pytest tests
"""

import sqlite3

import pytest
from report import task_costs

from proxy import db


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init_db()
    return sqlite3.connect(db.DB_PATH)


def call(task_id, cost=0.01, attempt=None):
    db.save_call({"timestamp": "2026-11-29", "router": "test", "task_id": task_id,
                  "attempt": attempt, "cost_usd": cost, "status_code": 200})


def test_doc_example_100_tasks(conn):
    # Problem doc 2.2b: 100 tasks start, 80 succeed, 10 fail, 10 are abandoned.
    outcomes = ["success"] * 80 + ["failed"] * 10 + ["abandoned"] * 10
    for i, outcome in enumerate(outcomes):
        call(f"t{i}")
        if outcome == "failed":  # failed tasks retried once: their spend must stay in the total
            call(f"t{i}", attempt=1)
            call(f"t{i}", attempt=2)
        db.save_outcome(f"t{i}", outcome)

    t = task_costs(conn)
    total = 0.01 * (100 + 2 * 10)
    assert t["terminal_tasks"] == 100
    assert t["terminal_spend"] == pytest.approx(total)
    assert t["cost_per_terminal_task"] == pytest.approx(total / 100)
    assert t["cost_per_successful_task"] == pytest.approx(total / 80)
    assert t["attempts"] == 90 + 10 * 2
    assert t["cost_per_attempt"] == pytest.approx(total / 110)
    assert (t["success_rate"], t["failure_rate"], t["abandon_rate"]) == pytest.approx((0.8, 0.1, 0.1))


def test_open_untracked_and_unpriced_are_reported_apart(conn):
    call("done")
    db.save_outcome("done", "success")
    call("running", cost=5.0)        # no outcome yet -> open, kept out of the ratios
    call(None)                       # no task id -> untracked
    call("done", cost=None)          # router reported no cost

    t = task_costs(conn)
    assert t["counts"]["open"] == 1 and t["open_spend"] == pytest.approx(5.0)
    assert t["cost_per_successful_task"] == pytest.approx(0.01)
    assert t["untracked_calls"] == 1
    assert t["unpriced_calls"] == 1


def test_no_tasks_gives_none_not_zero(conn):
    t = task_costs(conn)
    assert t["cost_per_successful_task"] is None and t["cost_per_attempt"] is None


def test_router_alias_is_never_priced_negative(monkeypatch):
    import pricing
    monkeypatch.setattr(pricing, "_prices", {"openrouter/auto": {"prompt": "-1", "completion": "-1"}})
    assert pricing.get_price("openrouter/auto") == {"prompt": 0.0, "completion": 0.0, "cache_read": 0.0}


def test_old_database_without_task_columns(tmp_path):
    old = sqlite3.connect(str(tmp_path / "old.db"))
    old.execute("CREATE TABLE calls (id INTEGER PRIMARY KEY)")
    assert task_costs(old) is None
