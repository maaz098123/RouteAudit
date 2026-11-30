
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
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from proxy.db import init_db, save_call, save_outcome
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
    app.state.http = httpx.AsyncClient()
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


@app.post("/routeaudit/tasks/{task_id}/outcome")
async def task_outcome(task_id: str, body: TaskOutcome):
    """The app reports how a task ended, so cost per task can count successes, failures and abandons."""
    if not save_outcome(task_id, body.outcome):
        return JSONResponse({"error": {"message": f"No calls logged for task '{task_id}'."}}, status_code=404)
    return {"task_id": task_id, "outcome": body.outcome}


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
    # Failed calls must still be logged: they are part of the real cost of a task.
    response = data = error_message = None
    start = time.time()
    try:
        response = await request.app.state.http.post(url, json=body, headers=headers, timeout=60)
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
    usage = info.get("usage") or {}

    # Only failed calls have an "error" section.
    if status_code != 200 and error_message is None:
        error = info.get("error")
        error_message = error.get("message") if isinstance(error, dict) else str(error)

    # The app can send IDs in headers so we can group calls. We never guess the grouping.
    session_id = request.headers.get("x-session-id")
    task_id = request.headers.get("x-task-id") or None

    # Save the call (column design by Maaz).
    save_call({
        "timestamp": datetime.now().isoformat(),
        "router": ROUTER_NAME,
        "session_id": session_id,
        "task_id": task_id,
        "attempt": parse_attempt(request.headers.get("x-attempt")),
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
        "response_body": json.dumps(data) if data is not None else (response.text if response else None),
        "error_message": error_message,
    })

    # Send the router's answer back to the app, unchanged.
    if response is None:  # router never answered
        return JSONResponse({"error": {"message": error_message}}, status_code=status_code)
    if data is None:  # non-JSON answer: pass the raw bytes through
        return Response(content=response.content, status_code=status_code,
                        media_type=response.headers.get("content-type"))
    return JSONResponse(content=data, status_code=status_code)