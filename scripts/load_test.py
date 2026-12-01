"""
RouteAudit - load test: how much delay does the proxy add, and does it lose any logs,
under concurrent traffic?

Starts two local servers:
  - a fake router that answers after a fixed delay, like a real model would
  - the REAL RouteAudit proxy (uvicorn), pointed at the fake router, logging to a temp folder
Then sends the same requests straight to the fake router and through the proxy, and compares.
No network, no real API key, and routeaudit.db is not touched.

Run it from the project folder:
    python scripts/load_test.py
    python scripts/load_test.py --requests 2000 --concurrency 100 --prompt-chars 400000
"""

import argparse
import asyncio
import os
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time

import httpx

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_PORT, PROXY_PORT = 8091, 8092


def serve_fake_router(port, delay):
    """The fake router: an OpenAI-style answer after `delay` seconds."""
    import uvicorn
    from fastapi import FastAPI, Request

    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        body = await request.json()
        await asyncio.sleep(delay)
        prompt_tokens = sum(len(m.get("content") or "") for m in body["messages"]) // 4
        return {
            "model": "fake/model",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 1, "cost": prompt_tokens * 1e-6},
        }

    uvicorn.run(app, port=port, log_level="warning")


def start(args, cwd, env=None):
    return subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def wait_until_up(url):
    for _ in range(100):
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise SystemExit(f"server at {url} did not start")


async def blast(url, n, concurrency, body, headers_for):
    """Send n requests, at most `concurrency` at a time. Returns (latencies, error descriptions, seconds)."""
    limits = httpx.Limits(max_connections=concurrency)
    semaphore = asyncio.Semaphore(concurrency)
    latencies, errors = [], []

    async with httpx.AsyncClient(limits=limits, timeout=120) as client:
        async def one(i):
            async with semaphore:
                start_time = time.perf_counter()
                try:
                    r = await client.post(url, json=body, headers=headers_for(i))
                    if r.status_code == 200:
                        latencies.append(time.perf_counter() - start_time)
                    else:
                        errors.append(f"HTTP {r.status_code}: {r.text[:100]}")
                except httpx.HTTPError as exc:
                    errors.append(type(exc).__name__)

        started = time.perf_counter()
        await asyncio.gather(*(one(i) for i in range(n)))
        return latencies, errors, time.perf_counter() - started


def percentile(values, p):
    return statistics.quantiles(values, n=100)[p - 1] if len(values) > 1 else (values or [0])[0]


def summary(name, latencies, errors, seconds):
    ms = [v * 1000 for v in latencies]
    print(f"  {name:<9} ok {len(latencies):>5}  errors {len(errors):>3}  {len(latencies) / seconds:7.1f} req/s   "
          f"p50 {percentile(ms, 50):7.1f} ms   p95 {percentile(ms, 95):7.1f} ms   p99 {percentile(ms, 99):7.1f} ms")
    return ms


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--delay", type=float, default=0.5, help="fake model answer time, seconds")
    parser.add_argument("--prompt-chars", type=int, default=8000, help="size of each prompt (~4 chars per token)")
    parser.add_argument("--serve-fake", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.serve_fake:
        serve_fake_router(FAKE_PORT, args.delay)
        return

    workdir = tempfile.mkdtemp(prefix="routeaudit-load-")
    env = dict(os.environ, ROUTER_BASE_URL=f"http://127.0.0.1:{FAKE_PORT}/v1",
               ROUTER_API_KEY="load-test-key", ROUTER_NAME="fake")
    fake = start([sys.executable, os.path.abspath(__file__), "--serve-fake", "--delay", str(args.delay)], workdir)
    proxy = start([sys.executable, "-m", "uvicorn", "proxy.main:app", "--app-dir", REPO,
                   "--port", str(PROXY_PORT), "--log-level", "warning"], workdir, env)
    try:
        wait_until_up(f"http://127.0.0.1:{FAKE_PORT}/docs")
        wait_until_up(f"http://127.0.0.1:{PROXY_PORT}/health")

        body = {"model": "fake/model", "messages": [
            {"role": "system", "content": "x" * args.prompt_chars},
            {"role": "user", "content": "hello"}]}
        headers_for = lambda i: {"x-task-id": f"task-{i // 4}", "x-attempt": "1", "x-session-id": f"s-{i // 4}"}  # noqa: E731

        print(f"\n{args.requests} requests, {args.concurrency} at a time, prompt {args.prompt_chars:,} chars, "
              f"fake model answers in {args.delay * 1000:.0f} ms\n")
        direct = summary("direct", *asyncio.run(blast(
            f"http://127.0.0.1:{FAKE_PORT}/v1/chat/completions", args.requests, args.concurrency, body, headers_for)))
        latencies, errors, seconds = asyncio.run(blast(
            f"http://127.0.0.1:{PROXY_PORT}/v1/chat/completions", args.requests, args.concurrency, body, headers_for))
        proxied = summary("proxied", latencies, errors, seconds)

        with sqlite3.connect(os.path.join(workdir, "routeaudit.db")) as conn:
            logged, with_task = conn.execute("SELECT COUNT(*), COUNT(task_id) FROM calls").fetchone()
        size_mb = os.path.getsize(os.path.join(workdir, "routeaudit.db")) / 1e6

        print(f"\n  added by RouteAudit:  p50 +{percentile(proxied, 50) - percentile(direct, 50):.1f} ms, "
              f"p95 +{percentile(proxied, 95) - percentile(direct, 95):.1f} ms, "
              f"p99 +{percentile(proxied, 99) - percentile(direct, 99):.1f} ms")
        print(f"  calls logged:         {logged} of {args.requests} sent ({with_task} with a task id)")
        print(f"  log size:             {size_mb:.1f} MB ({size_mb * 1e6 / max(logged, 1) / 1e3:.1f} KB per call)")
        if errors:
            print(f"  proxy errors:         {sorted(set(errors))[:5]}")
        lost = args.requests - logged
        print("\n  RESULT:", "PASS, no lost logs and no errors" if not errors and lost == 0
              else f"FAIL, {len(errors)} errors and {lost} calls not logged")
    finally:
        for p in (proxy, fake):
            p.terminate()
            p.wait(timeout=10)


if __name__ == "__main__":
    main()
