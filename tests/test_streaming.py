"""
Streaming (stream: true): the app must get each chunk as it arrives, and the call must still be
logged with its model and usage once the stream ends. Fake routers only, temp database.

Run it:   python -m pytest tests
"""

import asyncio
import json
import socket
import sqlite3
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from proxy import db, main

BODY = {"model": "some/model", "stream": True, "messages": [{"role": "user", "content": "count"}]}
SSE = {"content-type": "text/event-stream"}


def sse(*chunks):
    return [f"data: {json.dumps(c) if isinstance(c, dict) else c}\n\n".encode() for c in chunks]


CHUNKS = sse(
    {"model": "real/model", "choices": [{"delta": {"content": "1"}}]},
    {"model": "real/model", "choices": [{"delta": {"content": "2"}}]},
    {"model": "real/model", "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2, "cost": 0.001,
                                                    "prompt_tokens_details": {"cached_tokens": 4}}},
    "[DONE]",
)


def fake_stream(monkeypatch, status=200, headers=SSE, chunks=CHUNKS, break_after=None):
    async def body():
        for i, chunk in enumerate(chunks):
            if i == break_after:
                raise httpx.ReadError("router went away")
            yield chunk

    async def send(self, request, stream=False, **kwargs):
        assert stream, "streamed requests must be sent in streaming mode"
        return httpx.Response(status, headers=headers, content=body(), request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)


def logged():
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute("SELECT model_used, prompt_tokens, completion_tokens, cached_tokens, cost_usd, "
                            "status_code, error_message, response_body FROM calls").fetchall()


def test_stream_is_passed_through_and_logged_with_usage(client, monkeypatch):
    fake_stream(monkeypatch)
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.content == b"".join(CHUNKS)  # byte for byte what the router sent

    [(model, prompt, completion, cached, cost, status, error, body)] = logged()
    assert (model, prompt, completion, cached, cost, status, error) == ("real/model", 7, 2, 4, 0.001, 200, None)
    assert body == b"".join(CHUNKS).decode()


def test_stream_without_usage_is_logged_unpriced(client, monkeypatch):
    fake_stream(monkeypatch, chunks=CHUNKS[:2] + CHUNKS[3:])  # e.g. OpenAI without include_usage
    client.post("/v1/chat/completions", json=BODY)
    [(model, prompt, _, _, cost, _, error, _)] = logged()
    assert model == "real/model" and prompt is None and cost is None and error is None


def test_router_error_on_a_stream_request_is_handled_like_any_error(client, monkeypatch):
    fake_stream(monkeypatch, status=429, headers={"content-type": "application/json"},
                chunks=[b'{"error": {"message": "rate limited"}}'])
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.status_code == 429 and r.json()["error"]["message"] == "rate limited"
    assert logged()[0][5:7] == (429, "rate limited")


def test_stream_that_breaks_off_is_logged(client, monkeypatch):
    fake_stream(monkeypatch, break_after=2)
    r = client.post("/v1/chat/completions", json=BODY)
    assert r.content == b"".join(CHUNKS[:2])  # the app got what arrived before the break
    [(model, prompt, *_rest)] = logged()
    assert model == "real/model" and prompt is None
    assert _rest[4] == "Stream broke off: ReadError"


def test_error_sent_inside_the_stream_is_logged(client, monkeypatch):
    fake_stream(monkeypatch, chunks=CHUNKS[:1] + sse({"error": {"message": "provider overloaded"}}))
    client.post("/v1/chat/completions", json=BODY)
    assert logged()[0][6] == "provider overloaded"


def test_parse_stream_ignores_comments_and_junk():
    text = ": OPENROUTER PROCESSING\n\ndata: not json\n\n" + b"".join(CHUNKS).decode()
    assert main.parse_stream(text)["usage"]["prompt_tokens"] == 7


# --- Real servers: does the app get chunks AS THEY ARRIVE? -----------------------------------

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            return server
        time.sleep(0.05)
    raise RuntimeError("server did not start")


@pytest.fixture
def real_servers(tmp_path, monkeypatch):
    """A slow streaming fake router (1 chunk, 1 s pause, the rest) and the real proxy, both on real ports."""
    router = FastAPI()

    @router.post("/v1/chat/completions")
    async def chat():
        async def slow():
            yield CHUNKS[0]
            await asyncio.sleep(1)
            for chunk in CHUNKS[1:]:
                yield chunk
        return StreamingResponse(slow(), media_type="text/event-stream")

    router_port, proxy_port = free_port(), free_port()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init_db()
    monkeypatch.setattr(main, "ROUTER_BASE_URL", f"http://127.0.0.1:{router_port}/v1")
    servers = [serve(router, router_port), serve(main.app, proxy_port)]
    yield f"http://127.0.0.1:{proxy_port}/v1/chat/completions"
    for server in servers:
        server.should_exit = True


def test_chunks_reach_the_app_before_the_stream_ends(real_servers):
    start = time.perf_counter()
    arrivals = []
    with httpx.stream("POST", real_servers, json=BODY, timeout=10) as r:
        for _ in r.iter_raw():
            arrivals.append(time.perf_counter() - start)
    print(f"\nchunk arrival times: {[round(a, 2) for a in arrivals]}")
    # Buffering would deliver everything together after the router's 1 s pause.
    assert arrivals[-1] - arrivals[0] > 0.9
    assert logged()[0][:3] == ("real/model", 7, 2)


def test_app_that_disconnects_mid_stream_is_logged(real_servers):
    with httpx.stream("POST", real_servers, json=BODY, timeout=10) as r:
        next(r.iter_raw())  # read the first chunk, then hang up
    for _ in range(50):  # the proxy notices on its next write, ~1 s later
        if logged():
            break
        time.sleep(0.1)
    [(model, *_rest)] = logged()
    assert model == "real/model" and _rest[5] == "App disconnected before the stream ended"
