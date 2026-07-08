"""
Middleware Stack API — composes three layers:
  1. Request-context propagation (X-Request-ID)
  2. Scoped CORS (specific allowed origins only, no wildcard)
  3. Per-client rate limiting (X-Client-Id)

Assigned values:
  ALLOWED_ORIGIN = https://app-5ca1lz.example.com
  EXAM_ORIGIN    = https://exam.sanand.workers.dev
  RATE_LIMIT (B) = 12 requests / 10s
  EMAIL          = 24f3001385@ds.study.iitm.ac.in

NOTE ON DESIGN: CORS is handled manually inside the same middleware as the
rate limiter and request-context logic (rather than via Starlette's built-in
CORSMiddleware). This is deliberate: FastAPI's @app.middleware("http")
decorator registers as the OUTERMOST layer, so a rate-limit short-circuit
response returned from within it would otherwise never pass through a
separately-registered CORSMiddleware, and would be missing CORS headers.
Handling everything in one place guarantees every response — success, 429,
and preflight — gets correct CORS treatment.
"""

import time
import uuid
import threading
from collections import deque

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
EMAIL = "24f3001385@ds.study.iitm.ac.in"
ALLOWED_ORIGIN = "https://app-5ca1lz.example.com"
EXAM_ORIGIN = "https://exam.sanand.workers.dev"
ALLOWED_ORIGINS = {ALLOWED_ORIGIN, EXAM_ORIGIN}

RATE_LIMIT = 12
RATE_WINDOW_SECS = 10

app = FastAPI(title="Middleware Stack API")


def add_cors_headers(response: Response, origin: str):
    """Attach CORS headers only if the origin is on the allowlist.
    Never emits a wildcard; non-matching origins get nothing."""
    if origin and origin in ALLOWED_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Credentials"] = "false"
        response.headers["Access-Control-Expose-Headers"] = "X-Request-ID, Retry-After"
    return response


# --------------------------------------------------------------------------
# Rate limiter state: per-client sliding window
# --------------------------------------------------------------------------
CLIENT_BUCKETS = {}
_rl_lock = threading.Lock()


def check_rate_limit(client_id: str):
    now = time.monotonic()
    with _rl_lock:
        bucket = CLIENT_BUCKETS.setdefault(client_id, deque())
        while bucket and now - bucket[0] > RATE_WINDOW_SECS:
            bucket.popleft()

        if len(bucket) >= RATE_LIMIT:
            oldest = bucket[0]
            retry_after = max(1, int(RATE_WINDOW_SECS - (now - oldest)) + 1)
            return False, retry_after

        bucket.append(now)
        return True, 0


# --------------------------------------------------------------------------
# Single combined middleware: request context + CORS + rate limiting.
# --------------------------------------------------------------------------
@app.middleware("http")
async def middleware_stack(request: Request, call_next):
    origin = request.headers.get("Origin", "")

    # --- Request context: reuse inbound X-Request-ID or mint a new one ---
    incoming_id = request.headers.get("X-Request-ID")
    request_id = incoming_id if incoming_id else str(uuid.uuid4())
    request.state.request_id = request_id

    # --- CORS preflight: answer directly, never rate-limited ---
    if request.method == "OPTIONS":
        response = Response(status_code=200)
        if origin in ALLOWED_ORIGINS:
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
            requested_headers = request.headers.get("Access-Control-Request-Headers")
            response.headers["Access-Control-Allow-Headers"] = requested_headers or "*"
            response.headers["Access-Control-Max-Age"] = "600"
        add_cors_headers(response, origin)
        return response

    # --- Rate limiting (per X-Client-Id) ---
    client_id = request.headers.get("X-Client-Id", "anonymous")
    allowed, retry_after = check_rate_limit(client_id)
    if not allowed:
        response = JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Try again later."},
        )
        response.headers["Retry-After"] = str(retry_after)
        response.headers["X-Request-ID"] = request_id
        add_cors_headers(response, origin)
        return response

    # --- Normal request path ---
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    add_cors_headers(response, origin)
    return response


# --------------------------------------------------------------------------
# Endpoint
# --------------------------------------------------------------------------
@app.get("/ping")
async def ping(request: Request):
    return {"email": EMAIL, "request_id": request.state.request_id}


@app.get("/")
async def root():
    return {
        "status": "ok",
        "allowed_origin": ALLOWED_ORIGIN,
        "rate_limit": RATE_LIMIT,
        "window_secs": RATE_WINDOW_SECS,
    }