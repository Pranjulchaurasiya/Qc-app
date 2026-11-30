"""Readiness: can this server actually do its work? Used by Docker / a load balancer (GET /ready).

/health only says the process is alive (cheap, no dependencies). /ready checks:
- database reachable, and its schema at the latest migration (an old schema means a deploy went wrong)
- storage folder writable (photos / documents / references)
and reports - without failing on them - optional parts: AI provider, LiveKit, agent runner, autopilot.
"""
import uuid
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine
from app.core.migrate import _config


def _database() -> dict:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            try:
                current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            except Exception:
                current = None
        head = ScriptDirectory.from_config(_config()).get_current_head()
        ok = current == head
        return {"ok": ok, "schema": current, "expected": head,
                **({} if ok else {"error": "database schema is not at the latest migration"})}
    except Exception as e:
        return {"ok": False, "error": f"database not reachable: {type(e).__name__}"}


def _storage() -> dict:
    try:
        folder = Path(settings.storage_dir)
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / f".ready-{uuid.uuid4().hex}"
        probe.write_bytes(b"ok")
        probe.unlink()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": f"storage not writable: {type(e).__name__}"}


def readiness() -> tuple[bool, dict]:
    from app.services import video
    checks = {"database": _database(), "storage": _storage()}
    ready = all(c["ok"] for c in checks.values())
    info = {"ai_provider": settings.ai_provider, "ai_auto_decide": settings.ai_auto_decide,
            "livekit": video.livekit_enabled(), "agent_runner": settings.agent_runner,
            "autopilot": settings.autopilot_enabled, "login_required": settings.auth_enabled}
    return ready, {"status": "ready" if ready else "not_ready", "checks": checks, "settings": info}
