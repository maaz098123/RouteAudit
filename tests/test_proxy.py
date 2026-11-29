"""
Proxy failure paths: every failed call must still be logged, and odd input must not crash.
The router is faked (no network) and the DB is a temp file, so routeaudit.db is untouched.

Run it:   python -m pytest tests
"""

import os
import sqlite3

import httpx
import pytest

os.environ.setdefault("ROUTER_API_KEY", "test-key")  # main.py refuses to start without one

from fastapi.testclient import TestClient  # noqa: E402

from proxy import db, main  # noqa: E402
from proxy.mini_router import CHEAP_MODEL, STRONG_MODEL, choose_model  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init_db()
    return TestClient(main.app)


def fake_router(monkeypatch, result):
    """Make the proxy's upstream call return `result` (an httpx.Response) or raise it."""
    async def fake_post(self, url, **kwargs):
        if isinstance(result, Exception):
            raise result
        result.request = httpx.Request("POST", url)
        return result
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)


def logged_rows():
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute("SELECT status_code, error_message, model_used FROM calls").fetchall()


BODY = {"model": "some/model", "messages": [{"role": "user", "content": "hi"}]}


def test_ok_call_is_passed_through_and_logged(client, monkeypatch):
    fake_router(monkeypatch, httpx.Response(200, json={"model": "some/model", "usage": {"prompt_tokens": 3}}))
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 200 and r.json()["model"] == "some/model"
    assert logged_rows() == [(200, None, "some/model")]


def test_timeout_returns_504_and_is_logged(client, monkeypatch):
    fake_router(monkeypatch, httpx.ReadTimeout("slow"))
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 504
    assert logged_rows()[0][0] == 504


def test_unreachable_router_returns_502_and_is_logged(client, monkeypatch):
    fake_router(monkeypatch, httpx.ConnectError("refused"))
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 502
    assert "ConnectError" in logged_rows()[0][1]


def test_non_json_error_page_is_passed_through_and_logged(client, monkeypatch):
    fake_router(monkeypatch, httpx.Response(502, text="<html>Bad Gateway</html>"))
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 502 and "Bad Gateway" in r.text
    status, error, _ = logged_rows()[0]
    assert status == 502 and "Bad Gateway" in error


def test_json_error_with_string_error_field(client, monkeypatch):
    fake_router(monkeypatch, httpx.Response(429, json={"error": "rate limited"}))
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 429
    assert logged_rows()[0][:2] == (429, "rate limited")


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2]"])
def test_bad_request_body_returns_400(client, raw):
    r = client.post("/v1/chat/completions", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert logged_rows() == []  # nothing was sent upstream, so nothing to log


@pytest.mark.parametrize("messages", [
    [],
    [{"role": "assistant", "content": None, "tool_calls": []}],
    [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}],
    "not a list",
])
def test_mini_router_survives_odd_messages(messages):
    assert choose_model(messages) == CHEAP_MODEL


def test_mini_router_reads_multimodal_text():
    messages = [{"role": "user", "content": [{"type": "text", "text": "Explain this"}]}]
    assert choose_model(messages) == STRONG_MODEL
