import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import auth, dashboard, inspections, masters, purchase_orders, users
from app.checklist import CHECKLIST
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.health import readiness
from app.core.logging_setup import request_id, setup_logging
from app.core.migrate import startup_lock, upgrade_database
from app.seed import seed
from app.agent.runner import AgentRunner
from app.services import autopilot, jobs, sample_features, video  # noqa: F401 (registers its job handler)

setup_logging()
log = logging.getLogger("qc.http")


def _autopilot_pass() -> None:
    with SessionLocal() as db:
        autopilot.run_once(db)


async def _autopilot_loop() -> None:
    """Checks every AUTOPILOT_CHECK_MINUTES for clean inspections that waited long enough (only when enabled)."""
    while True:
        await asyncio.sleep(settings.autopilot_check_minutes * 60)
        try:
            await asyncio.to_thread(_autopilot_pass)
        except Exception:  # never let a bad pass stop the loop
            logging.getLogger("qc.autopilot").exception("autopilot pass failed")


async def _jobs_loop() -> None:
    """Runs background jobs left over by a restart / crash and retries failed ones (services/jobs.py)."""
    while True:
        try:
            await asyncio.to_thread(jobs.run_due, SessionLocal)
        except Exception:  # never let a bad pass stop the loop
            logging.getLogger("qc.jobs").exception("job pass failed")
        await asyncio.sleep(settings.job_poll_seconds)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Photo checks are blocking (they wait for the AI) and run in this thread pool - default is only 40.
    anyio.to_thread.current_default_thread_limiter().total_tokens = settings.api_threads
    with startup_lock():     # several API processes start together: one at a time (PostgreSQL)
        if settings.db_auto_migrate:
            upgrade_database()   # Alembic migrations (handles new and older local databases)
        if settings.seed_demo_data:
            with SessionLocal() as db:
                seed(db)
    tasks = []
    if settings.autopilot_enabled:
        tasks.append(asyncio.create_task(_autopilot_loop()))
    if settings.job_runner == "embedded":
        tasks.append(asyncio.create_task(_jobs_loop()))
    if settings.agent_runner == "embedded" and video.livekit_enabled():
        tasks.append(asyncio.create_task(AgentRunner().run_forever()))   # live agents for this server
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)   # let the runner hand its agents back


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
# CORS: which other websites (e.g. the SRM portal) may call this API from the browser. CORS_ORIGINS="*" allows all
# (local testing); in production list the SRM domains, e.g. "https://srm.company.com,https://srm-staging.company.com".
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["X-Request-ID", "Content-Disposition"])


@app.middleware("http")
async def request_log(request: Request, call_next):
    """Request id (X-Request-ID in and out) + one log line per API request with status and duration."""
    rid = request.headers.get("x-request-id", "")[:64] or uuid.uuid4().hex[:12]
    token = request_id.set(rid)
    start = time.perf_counter()
    try:
        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled error", extra={"method": request.method, "path": request.url.path, "status": 500})
            response = JSONResponse({"detail": "Internal server error", "request_id": rid}, status_code=500)
        response.headers["X-Request-ID"] = rid
        path = request.url.path
        if path.startswith("/app"):   # page files: always ask the server (cheap 304 via ETag), so an update shows on
            response.headers["Cache-Control"] = "no-cache"   # the next reload, not an old cached copy (2026-12-07)
        if path.startswith("/api/"):   # skip static files and health probes to keep logs useful
            ms = round((time.perf_counter() - start) * 1000, 1)
            level = logging.WARNING if response.status_code >= 500 else logging.INFO
            log.log(level, "%s %s -> %s (%.1f ms)", request.method, path, response.status_code, ms,
                    extra={"method": request.method, "path": path, "status": response.status_code, "duration_ms": ms,
                           "client": request.client.host if request.client else None})
        return response
    finally:
        request_id.reset(token)   # only after the log line, so it carries the request id

app.include_router(auth.router)
app.include_router(purchase_orders.router)
app.include_router(inspections.router)
app.include_router(dashboard.router)
app.include_router(users.router)
app.include_router(masters.router)


app.mount("/app", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="app")


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/app/")


@app.get("/api/checklist", tags=["checklist"])
def checklist():
    return [c.__dict__ for c in CHECKLIST]


@app.get("/health")
def health():
    """Liveness: the process answers. No dependencies checked (see /ready)."""
    return {"status": "ok", "ai_provider": settings.ai_provider}


@app.get("/ready")
def ready():
    """Readiness: database reachable and at the latest migration, storage writable. 503 when not ready."""
    ok, body = readiness()
    return JSONResponse(body, status_code=200 if ok else 503)
