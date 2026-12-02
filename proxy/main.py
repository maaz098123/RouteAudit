
"""
RouteAudit: passthrough proxy that logs every call to SQLite,
with an optional mini router (model "routeaudit/auto").

Your app calls THIS server instead of the router.
This server forwards the request, returns the answer unchanged,
and saves the details of every call to routeaudit.db.

Run it:   uvicorn proxy.main:app --reload --port 8001
          (run from inside the routeaudit/ folder)
"""

import hashlib
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from proxy.db import init_db, save_call, save_outcome, save_signal
from proxy.mini_router import AUTO_MODEL_NAME, choose_model

# ---------------------------------------------------------------------------
# SETUP
# ---------------------------------------------------------------------------

load_dotenv()

ROUTER_BASE_URL = os.getenv("ROUTER_BASE_URL", "https://openrouter.ai/api/v1")
ROUTER_API_KEY = os.getenv("ROUTER_API_KEY")
ROUTER_NAME = os.getenv("ROUTER_NAME", "openrouter")

if not ROUTER_API_KEY:
    raise RuntimeError("ROUTER_API_KEY is missing. Put it in your .env file.")

@asynccontextmanager
async def lifespan(app):
    # One shared client: creating one per request costs ~0.4s (it reloads SSL certificates).
    # Keep up to 100 connections open: the default 20 makes busy traffic reconnect over and over.
    app.state.http = httpx.AsyncClient(limits=httpx.Limits(max_connections=100, max_keepalive_connections=100))
    yield
    await app.state.http.aclose()


app = FastAPI(title="RouteAudit proxy", lifespan=lifespan)
init_db()  # creates routeaudit.db and the calls table on first run


@app.get("/health")
async def health():
    return {"status": "ok"}


def make_prompt_hash(messages) -> str:
    """Short fingerprint of the conversation. Same question twice -> same hash -> retry."""
    text = json.dumps(messages, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def parse_attempt(value):
    """x-attempt header -> positive int, or None. A bad value must not break the app's call."""
    try:
        attempt = int(value)
    except (TypeError, ValueError):
        return None
    return attempt if attempt > 0 else None


class TaskOutcome(BaseModel):
    outcome: Literal["success", "failed", "abandoned"]


@app.post("/routeaudit/tasks/{task_id:path}/outcome")  # :path, so task ids may contain "/"
async def task_outcome(task_id: str, body: TaskOutcome):
    """The app reports how a task ended, so cost per task can count successes, failures and abandons."""
    if not save_outcome(task_id, body.outcome):
        return JSONResponse({"error": {"message": f"No calls logged for task '{task_id}'."}}, status_code=404)
    return {"task_id": task_id, "outcome": body.outcome}


class TaskSignal(BaseModel):
    signal: str = Field(min_length=1, max_length=100)  # e.g. "ticket_reopened"
    bad: bool = True                                   # False for a good sign, e.g. "customer_thanked"


@app.post("/routeaudit/tasks/{task_id:path}/signal")  # :path, so task ids may contain "/"
async def task_signal(task_id: str, body: TaskSignal):
    """The app reports something that happened to a task later, days after it finished (problem doc feature 4)."""
    if not save_signal(task_id, body.signal, body.bad):
        return JSONResponse({"error": {"message": f"No calls logged for task '{task_id}'."}}, status_code=404)
    return {"task_id": task_id, "signal": body.signal, "bad": body.bad}


def log_call(request, body, requested_model, status_code, duration_ms, info, response_body, error_message):
    """Save one call. `info` is the router's answer (or, for a stream, its model and usage)."""
    usage = info.get("usage") or {}

    # Only failed calls have an "error" section (a stream can also carry one mid-way).
    error = info.get("error")
    if error_message is None and (status_code != 200 or error):
        error_message = error.get("message") if isinstance(error, dict) else str(error)

    # Save the call (column design by Maaz). The app can send IDs in headers so we can
    # group calls. We never guess the grouping.
    save_call({
        "timestamp": datetime.now().isoformat(),
        "router": ROUTER_NAME,
        "session_id": request.headers.get("x-session-id"),
        "task_id": request.headers.get("x-task-id") or None,
        "attempt": parse_attempt(request.headers.get("x-attempt")),
        "task_type": request.headers.get("x-task-type") or None,
        # Shadow sampling may replay this request on another model unless the app opts out.
        "replay_allowed": 0 if (request.headers.get("x-routeaudit-replay") or "").lower() == "deny" else 1,
        "requested_model": requested_model,
        "model_used": info.get("model"),
        "status_code": status_code,
        "duration_ms": duration_ms,
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        "cost_usd": usage.get("cost"),
        "prompt_hash": make_prompt_hash(body.get("messages")),
        "request_body": json.dumps(body),
        "response_body": response_body,
        "error_message": error_message,
    })


def parse_stream(text) -> dict:
    """
    Model, usage and any error from an OpenAI-style stream ("data: {...}" lines).
    Usage comes in the last chunk; a router that sends none (OpenAI without
    stream_options.include_usage) leaves it empty, and the report counts the call as unpriced.
    """
    info = {}
    for line in text.splitlines():
        payload = line[5:].strip() if line.startswith("data:") else ""
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except ValueError:
            continue
        if isinstance(chunk, dict):
            info["model"] = info.get("model") or chunk.get("model")
            for key in ("usage", "error"):
                if chunk.get(key):
                    info[key] = chunk[key]
    return info


async def relay(response, request, body, requested_model, start):
    """Pass the router's stream to the app chunk by chunk, then log the whole call."""
    chunks, error_message, finished = [], None, False
    try:
        async for chunk in response.aiter_raw():
            chunks.append(chunk)
            yield chunk
        finished = True
    except httpx.HTTPError as exc:  # headers are already sent, so the app just sees the stream end early
        error_message = f"Stream broke off: {type(exc).__name__}"
    finally:
        if not finished and error_message is None:
            error_message = "App disconnected before the stream ended"
        text = b"".join(chunks).decode("utf-8", errors="replace")
        # Log before any await: if the app disconnected, this task is being cancelled.
        log_call(request, body, requested_model, 200, int((time.time() - start) * 1000),
                 parse_stream(text), text, error_message)
        await response.aclose()


# ---------------------------------------------------------------------------
# The passthrough endpoint
# ---------------------------------------------------------------------------

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": {"message": "Request body must be valid JSON."}}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": {"message": "Request body must be a JSON object."}}, status_code=400)

    # Remember what the app asked for, before our mini router changes it.
    requested_model = body.get("model")

    # Our own mini router: "routeaudit/auto" means the proxy picks the model.
    if requested_model == AUTO_MODEL_NAME:
        body["model"] = choose_model(body.get("messages", []))

    # Written by Maaz: headers for the router.
    headers = {
        "Authorization": f"Bearer {ROUTER_API_KEY}",
        "Content-Type": "application/json",
    }

    # Written by Maaz: forward the request, timed.
    url = ROUTER_BASE_URL + "/chat/completions"
    http = request.app.state.http
    # Failed calls must still be logged: they are part of the real cost of a task.
    response = data = error_message = None
    start = time.time()
    try:
        if body.get("stream") is True:
            response = await http.send(http.build_request("POST", url, json=body, headers=headers, timeout=60),
                                       stream=True)
            if response.status_code == 200 and "text/event-stream" in response.headers.get("content-type", ""):
                return StreamingResponse(
                    relay(response, request, body, requested_model, start),
                    media_type=response.headers["content-type"],
                )
            try:  # not a stream (usually an error answer): read it and handle it like any other
                await response.aread()
            finally:
                await response.aclose()
        else:
            response = await http.post(url, json=body, headers=headers, timeout=60)
        status_code = response.status_code
        data = response.json()
    except httpx.TimeoutException:
        status_code, error_message = 504, "Router timed out after 60s"
    except httpx.HTTPError as exc:
        status_code, error_message = 502, f"Could not reach router: {type(exc).__name__}"
    except ValueError:  # router answered, but not with JSON (e.g. an HTML error page)
        error_message = f"Non-JSON response from router: {response.text[:200]}"
    duration_ms = int((time.time() - start) * 1000)

    info = data if isinstance(data, dict) else {}
    log_call(request, body, requested_model, status_code, duration_ms, info,
             json.dumps(data) if data is not None else (response.text if response else None), error_message)

    # Send the router's answer back to the app, unchanged.
    if response is None:  # router never answered
        return JSONResponse({"error": {"message": error_message}}, status_code=status_code)
    if data is None:  # non-JSON answer: pass the raw bytes through
        return Response(content=response.content, status_code=status_code,
                        media_type=response.headers.get("content-type"))
    return JSONResponse(content=data, status_code=status_code)