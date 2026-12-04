"""Background jobs kept in the database: the AI root-cause call ("rca") and the critical-failure alert ("alert").

Before (until 2026-12-02) both ran in a plain thread: a restart, deploy or crash while the AI was still thinking
lost the cause / the Teams message for good. Now:

1. `enqueue()` adds the job in the SAME transaction as the capture / QC review - both are saved, or neither.
2. `kick()` runs it at once in a thread after the commit (no waiting for the next poll).
3. Every API process polls (`run_due`, every JOB_POLL_SECONDS) for jobs that are due: new ones nobody ran,
   retries after an error (back-off 30 s, 60 s, 120 s ...), and jobs whose runner went silent (crash / restart:
   still "running" after JOB_STALE_SECONDS). A conditional UPDATE claims a job, so two processes never run
   the same job at the same moment.

At-least-once: a crash after the webhook POST but before the job is marked done sends that alert again.
"""
import logging
import os
import socket
import threading
from collections.abc import Callable
from datetime import timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.models import BackgroundJob, JobStatus, utcnow

log = logging.getLogger("qc.jobs")
WORKER = f"{socket.gethostname()}:{os.getpid()}"
KEEP_DONE_DAYS = 7
_HANDLERS: dict[str, Callable[[sessionmaker, dict], None]] = {}


def handler(kind: str):
    """Register the function that runs jobs of this kind: fn(session_factory, payload). Raise to retry."""
    def register(fn):
        _HANDLERS[kind] = fn
        return fn
    return register


def enqueue(db: Session, kind: str, payload: dict) -> BackgroundJob:
    """Add a job to the caller's transaction - the caller commits, then calls kick()."""
    job = BackgroundJob(kind=kind, payload=payload, status=JobStatus.PENDING, attempts=0, run_after=utcnow(),
                        worker="", error="")
    db.add(job)
    return job


def kick(db: Session, *jobs: BackgroundJob | None) -> None:
    """Run just-committed jobs now in a background thread. If this process dies first, run_due picks them up."""
    ids = [j.id for j in jobs if j is not None and j.id is not None]
    if ids:
        factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)   # same database as the caller
        threading.Thread(target=_run_ids, args=(factory, ids), daemon=True).start()


def _run_ids(factory: sessionmaker, ids: list[int]) -> None:
    for job_id in ids:
        run_one(factory, job_id)


def _due(now):
    stale = now - timedelta(seconds=settings.job_stale_seconds)
    return or_(and_(BackgroundJob.status == JobStatus.PENDING, BackgroundJob.run_after <= now),
               and_(BackgroundJob.status == JobStatus.RUNNING, BackgroundJob.started_at < stale))


def run_one(factory: sessionmaker, job_id: int) -> bool:
    """Claim and run one job. False if it was not due or another process has it. Never raises."""
    try:
        now = utcnow()
        with factory() as db:
            claimed = db.execute(update(BackgroundJob).where(
                BackgroundJob.id == job_id, _due(now), BackgroundJob.attempts < settings.job_max_attempts,
            ).values(status=JobStatus.RUNNING, worker=WORKER, started_at=now,
                     attempts=BackgroundJob.attempts + 1)).rowcount == 1
            db.commit()
            if not claimed:
                return False
            job = db.get(BackgroundJob, job_id)
            kind, payload, attempts = job.kind, dict(job.payload or {}), job.attempts
    except Exception:
        log.exception("could not claim job %s", job_id)
        return False

    error, fn = "", _HANDLERS.get(kind)
    try:
        if fn is None:
            raise LookupError(f"unknown job kind {kind!r}")
        fn(factory, payload)
    except Exception as e:   # a job problem must never affect inspections
        error = f"{type(e).__name__}: {e}"[:2000]
        log.warning("job %s (%s) attempt %s failed: %s", job_id, kind, attempts, error)

    try:
        _finish(factory, job_id, attempts, error, give_up=fn is None)
    except Exception:
        log.exception("could not save the result of job %s", job_id)   # stays "running": retried when stale
    return True


def _finish(factory: sessionmaker, job_id: int, attempts: int, error: str, give_up: bool = False) -> None:
    now = utcnow()
    if not error:
        values = dict(status=JobStatus.DONE, finished_at=now, error="")
    elif give_up or attempts >= settings.job_max_attempts:
        values = dict(status=JobStatus.FAILED, finished_at=now, error=error)
        log.error("job %s gave up after %s attempt(s): %s", job_id, attempts, error)
    else:
        backoff = min(settings.job_retry_seconds * 2 ** (attempts - 1), 3600)
        values = dict(status=JobStatus.PENDING, run_after=now + timedelta(seconds=backoff), error=error)
    with factory() as db:
        # only if still ours - a job taken over as stale belongs to the other process now
        db.execute(update(BackgroundJob).where(BackgroundJob.id == job_id, BackgroundJob.worker == WORKER,
                                               BackgroundJob.status == JobStatus.RUNNING).values(**values))
        db.commit()


def run_due(factory: sessionmaker, limit: int = 20) -> int:
    """One poll: give up stale jobs that used all attempts, run due jobs, delete old finished ones."""
    import app.services.alerts  # noqa: F401  (registers the handlers)
    import app.services.integrity  # noqa: F401
    import app.services.rca  # noqa: F401
    now = utcnow()
    with factory() as db:
        stale = now - timedelta(seconds=settings.job_stale_seconds)
        db.execute(update(BackgroundJob).where(
            BackgroundJob.status == JobStatus.RUNNING, BackgroundJob.started_at < stale,
            BackgroundJob.attempts >= settings.job_max_attempts,
        ).values(status=JobStatus.FAILED, finished_at=now, error="runner stopped during the last attempt"))
        db.execute(delete(BackgroundJob).where(BackgroundJob.status == JobStatus.DONE,
                                               BackgroundJob.finished_at < now - timedelta(days=KEEP_DONE_DAYS)))
        db.commit()
        ids = db.scalars(select(BackgroundJob.id).where(_due(now), BackgroundJob.attempts < settings.job_max_attempts)
                         .order_by(BackgroundJob.id).limit(limit)).all()
    return sum(run_one(factory, i) for i in ids)
