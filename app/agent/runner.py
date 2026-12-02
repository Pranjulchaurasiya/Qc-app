"""Runs live QC agents from the `agent_jobs` table (replaces the API's in-memory subprocess dict).

- `request_agent()` (API): one active job per inspection, guaranteed by the database (unique `active_slot`),
  so vendor and QC pressing "start" together still get one agent.
- `AgentRunner` (in the API process with AGENT_RUNNER=embedded, or alone with `python -m app.agent.service`):
  every few seconds it
    1. reaps agent processes that ended (finished / failed),
    2. heartbeats the jobs it runs,
    3. takes over jobs whose runner stopped heartbeating (crash, restart) - they start again,
    4. claims requested jobs (atomic UPDATE, so two runners never start the same job) and starts each agent
       as its own process (video decoding never slows the API down).
  On shutdown it stops its agents and puts their jobs back to "requested", so the next runner restarts them.
- An agent that crashes while its inspection is in progress is started again (up to AGENT_MAX_ATTEMPTS).
- Each agent checks it still owns its job (`still_owner`) and leaves the call when another runner took over -
  a runner killed hard leaves its agents running, and two agents must never run one call.
"""
import asyncio
import logging
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import AgentJob, AgentJobStatus, Inspection, InspectionStatus

log = logging.getLogger("qc.agent.runner")
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def request_agent(db: Session, inspection_id: int, user_id: int | None) -> tuple[AgentJob, bool]:
    """The inspection's active agent job, creating it if there is none. Returns (job, created)."""
    active = db.scalar(select(AgentJob).where(AgentJob.active_slot == inspection_id))
    if active:
        return active, False
    job = AgentJob(inspection_id=inspection_id, active_slot=inspection_id, status=AgentJobStatus.REQUESTED,
                   requested_by_id=user_id)
    db.add(job)
    try:
        db.commit()
    except IntegrityError:   # someone requested it at the same moment: use theirs
        db.rollback()
        return db.scalar(select(AgentJob).where(AgentJob.active_slot == inspection_id)), False
    return job, True


def still_owner(session_factory: Callable[[], Session], job_id: int, runner: str) -> bool:
    """For the agent process: is its job still running under the runner that started it?"""
    with session_factory() as db:
        job = db.get(AgentJob, job_id)
        return job is not None and job.status == AgentJobStatus.RUNNING and job.worker == runner


def latest_job(db: Session, inspection_id: int) -> AgentJob | None:
    return db.scalar(select(AgentJob).where(AgentJob.inspection_id == inspection_id).order_by(AgentJob.id.desc()))


class Process(Protocol):
    pid: int
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


def spawn_agent_process(job: AgentJob) -> Process:
    # --job / --runner: the agent checks it still owns the job and leaves the call if another runner took over
    return subprocess.Popen([sys.executable, "-m", "app.agent.livekit_worker", "--inspection", str(job.inspection_id),
                             "--job", str(job.id), "--runner", job.worker], cwd=PROJECT_ROOT)


def _finish(job: AgentJob, status: AgentJobStatus, when: datetime, exit_code: int | None = None, error: str = "") -> None:
    job.status, job.active_slot, job.finished_at = status, None, when
    job.exit_code, job.error = exit_code, error
    job.pid = None


def _requeue(job: AgentJob, error: str) -> None:
    job.status, job.worker, job.pid, job.heartbeat_at, job.error = AgentJobStatus.REQUESTED, "", None, None, error


class AgentRunner:
    def __init__(self, session_factory: Callable[[], Session] = SessionLocal,
                 spawn: Callable[[AgentJob], Process] = spawn_agent_process, name: str | None = None) -> None:
        self.session_factory = session_factory
        self.spawn = spawn
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.procs: dict[int, Process] = {}   # job id -> agent process started by this runner

    # ---------- one pass ----------
    def tick(self, now: datetime | None = None) -> None:
        now = now or _now()
        with self.session_factory() as db:
            self._reap(db, now)
            self._heartbeat(db, now)
            self._recover_stale(db, now)
            self._claim(db, now)

    def _reap(self, db: Session, now: datetime) -> None:
        for job_id, proc in list(self.procs.items()):
            code = proc.poll()
            if code is None:
                continue
            del self.procs[job_id]
            job = db.get(AgentJob, job_id)
            if job is not None:
                db.refresh(job)   # read the current owner, not a cached one
            # only finish a job this runner still owns (another runner may have taken it over meanwhile)
            if job is not None and job.status == AgentJobStatus.RUNNING and job.worker == self.name:
                insp = db.get(Inspection, job.inspection_id) if code != 0 else None
                if (code != 0 and insp is not None and insp.status == InspectionStatus.IN_PROGRESS
                        and job.attempts < settings.agent_max_attempts):
                    # crashed mid-call (failover test 2026-12-02: the vendor was left with no agent): start again,
                    # it continues with the checks still pending
                    _requeue(job, f"agent exited with code {code} - restarted")
                    log.warning("agent job %s for inspection %s crashed (exit %s) - restarting", job_id,
                                job.inspection_id, code)
                    continue
                _finish(job, AgentJobStatus.FINISHED if code == 0 else AgentJobStatus.FAILED, now, code,
                        "" if code == 0 else f"agent exited with code {code}")
                log.info("agent job %s for inspection %s ended (exit %s)", job_id, job.inspection_id, code)
        db.commit()

    def _heartbeat(self, db: Session, now: datetime) -> None:
        for job_id, proc in list(self.procs.items()):
            beat = db.execute(update(AgentJob).where(AgentJob.id == job_id, AgentJob.worker == self.name,
                                                     AgentJob.status == AgentJobStatus.RUNNING)
                              .values(heartbeat_at=now))
            if beat.rowcount == 0:   # job no longer ours (taken over or ended): never leave a second agent running
                log.warning("agent job %s is no longer owned by %s - stopping its agent", job_id, self.name)
                if proc.poll() is None:
                    proc.terminate()
                del self.procs[job_id]
        db.commit()

    def _recover_stale(self, db: Session, now: datetime) -> None:
        """Jobs whose runner stopped heartbeating (crashed / restarted): start them again, a few times at most."""
        limit = now - timedelta(seconds=settings.agent_stale_seconds)
        stale = db.scalars(select(AgentJob).where(
            AgentJob.status == AgentJobStatus.RUNNING, AgentJob.worker != self.name,
            or_(AgentJob.heartbeat_at.is_(None), AgentJob.heartbeat_at < limit))).all()
        for job in stale:
            insp = db.get(Inspection, job.inspection_id)
            restart = (insp is not None and insp.status == InspectionStatus.IN_PROGRESS
                       and job.attempts < settings.agent_max_attempts)
            if self._take_over(db, job, restart, now):
                log.warning("agent job %s: runner %s stopped - %s", job.id, job.worker,
                            "restarting the agent" if restart else "marked failed")

    def _take_over(self, db: Session, job: AgentJob, restart: bool, now: datetime) -> bool:
        """Take a stale job over - atomically, and only if it is still owned by the same silent runner with the
        same old heartbeat. Two runners seeing the same stale job at the same moment: only one wins (the other's
        UPDATE matches nothing), so an agent is never started twice."""
        values = ({"status": AgentJobStatus.REQUESTED, "worker": "", "pid": None, "heartbeat_at": None,
                   "error": f"runner {job.worker} stopped - restarted"} if restart else
                  {"status": AgentJobStatus.FAILED, "active_slot": None, "finished_at": now, "pid": None,
                   "error": f"runner {job.worker} stopped"})
        cond = [AgentJob.id == job.id, AgentJob.status == AgentJobStatus.RUNNING, AgentJob.worker == job.worker]
        cond.append(AgentJob.heartbeat_at.is_(None) if job.heartbeat_at is None else AgentJob.heartbeat_at == job.heartbeat_at)
        won = db.execute(update(AgentJob).where(*cond).values(**values)).rowcount == 1
        db.commit()
        db.expire(job)
        return won

    def _claim(self, db: Session, now: datetime) -> None:
        free = settings.agent_max_concurrent - len(self.procs)
        if free <= 0:
            return
        waiting = db.scalars(select(AgentJob).where(AgentJob.status == AgentJobStatus.REQUESTED)
                             .order_by(AgentJob.id).limit(free)).all()
        for job in waiting:
            insp = db.get(Inspection, job.inspection_id)
            if insp is None or insp.status != InspectionStatus.IN_PROGRESS:
                _finish(job, AgentJobStatus.CANCELLED, now, error="inspection is not in progress")
                db.commit()
                continue
            claimed = db.execute(update(AgentJob).where(AgentJob.id == job.id, AgentJob.status == AgentJobStatus.REQUESTED)
                                 .values(status=AgentJobStatus.RUNNING, worker=self.name, started_at=now,
                                         heartbeat_at=now, attempts=AgentJob.attempts + 1))
            db.commit()
            if claimed.rowcount != 1:   # another runner took it first
                continue
            db.refresh(job)
            try:
                proc = self.spawn(job)
            except Exception as e:
                _finish(job, AgentJobStatus.FAILED, now, error=f"could not start agent: {e}")
                db.commit()
                continue
            self.procs[job.id] = proc
            job.pid = proc.pid
            db.commit()
            log.info("agent job %s started for inspection %s (pid %s)", job.id, job.inspection_id, proc.pid)

    # ---------- lifecycle ----------
    def shutdown(self) -> None:
        """Stop this runner's agents and hand their jobs back, so the next runner restarts them."""
        if not self.procs:
            return
        with self.session_factory() as db:
            for job_id, proc in list(self.procs.items()):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                job = db.get(AgentJob, job_id)
                if job is not None and job.status == AgentJobStatus.RUNNING:
                    _requeue(job, f"runner {self.name} shut down - restarted")
            db.commit()
        self.procs.clear()

    async def run_forever(self) -> None:
        log.info("agent runner %s started", self.name)
        try:
            while True:
                try:
                    await asyncio.to_thread(self.tick)
                except Exception:
                    log.exception("agent runner pass failed")
                await asyncio.sleep(settings.agent_poll_seconds)
        finally:
            await asyncio.to_thread(self.shutdown)
