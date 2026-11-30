import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api import auth, dashboard, inspections, masters, purchase_orders, users
from app.checklist import CHECKLIST
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.migrate import upgrade_database
from app.seed import seed
from app.agent.runner import AgentRunner
from app.services import autopilot, video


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


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.db_auto_migrate:
        upgrade_database()   # Alembic migrations (handles new and older local databases)
    if settings.seed_demo_data:
        with SessionLocal() as db:
            seed(db)
    tasks = []
    if settings.autopilot_enabled:
        tasks.append(asyncio.create_task(_autopilot_loop()))
    if settings.agent_runner == "embedded" and video.livekit_enabled():
        tasks.append(asyncio.create_task(AgentRunner().run_forever()))   # live agents for this server
    yield
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)   # let the runner hand its agents back


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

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
    return {"status": "ok", "ai_provider": settings.ai_provider}
