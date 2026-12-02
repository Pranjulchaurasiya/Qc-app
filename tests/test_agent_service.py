"""Agent jobs and runner (LEFT_WORK #9): one agent per inspection, survives runner restarts and crashes.
Uses its own temporary database file and fake agent processes."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from conftest import login
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.agent.runner import AgentRunner, latest_job, request_agent
from app.core.config import settings
from app.core.database import Base
from app.models import AgentJob, AgentJobStatus, Inspection, InspectionStatus, PurchaseOrder, User

T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


class FakeProc:
    _pids = iter(range(5000, 9000))

    def __init__(self):
        self.pid, self.code, self.terminated = next(FakeProc._pids), None, False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated, self.code = True, -15

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def Session(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'agents.db').as_posix()}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _inspection(Session, status=InspectionStatus.IN_PROGRESS) -> int:
    with Session() as db:
        user = User(username=f"v{uuid.uuid4().hex[:6]}", password_hash="x", role="vendor", vendor_code="V1")
        po = PurchaseOrder(po_number=f"P{uuid.uuid4().hex[:6]}", vendor_code="V1", article_number="A", style_number="S",
                           color_name="RED", mc="M", barcode_number="1", taffeta_number="2", sizes=["M"])
        db.add_all([user, po])
        db.flush()
        insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name="RED", size="M", status=status)
        db.add(insp)
        db.commit()
        return insp.id


def _runner(Session, name):
    started = []
    def spawn(job):
        proc = FakeProc()
        started.append((job.inspection_id, proc))
        return proc
    return AgentRunner(session_factory=Session, spawn=spawn, name=name), started


def _job(Session, job_id):
    with Session() as db:
        return db.get(AgentJob, job_id)


def test_one_active_job_per_inspection(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, created = request_agent(db, iid, None)
        again, created_again = request_agent(db, iid, None)
    assert created and not created_again and again.id == job.id
    with Session() as db, pytest.raises(IntegrityError):   # the database itself refuses a second active job
        db.add(AgentJob(inspection_id=iid, active_slot=iid))
        db.commit()


def test_two_runners_never_start_the_same_agent(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started_a = _runner(Session, "a")
    b, started_b = _runner(Session, "b")
    a.tick(T0)
    b.tick(T0)
    assert len(started_a) == 1 and started_b == []
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.RUNNING and j.worker == "a" and j.pid == started_a[0][1].pid and j.attempts == 1


def test_finished_agent_frees_the_inspection(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    started[0][1].code = 0
    a.tick(T0 + timedelta(seconds=2))
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.FINISHED and j.active_slot is None and j.exit_code == 0
    with Session() as db:
        new, created = request_agent(db, iid, None)   # can be started again later
    assert created and new.id != job.id


def test_crashed_agent_is_restarted_then_failed_after_max_attempts(Session, monkeypatch):
    """Failover test 2026-12-02: a crashed agent left the vendor mid-call with no agent. It now restarts."""
    monkeypatch.setattr(settings, "agent_max_attempts", 2)
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    started[0][1].code = 1                       # crash
    a.tick(T0 + timedelta(seconds=2))            # reaped -> requeued -> started again in the same pass
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.RUNNING and j.attempts == 2 and "restarted" in j.error and len(started) == 2
    started[1][1].code = 1                       # crashes again: attempts used up
    a.tick(T0 + timedelta(seconds=4))
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.FAILED and "code 1" in j.error and j.active_slot is None and len(started) == 2


def test_crashed_agent_of_a_closed_inspection_is_not_restarted(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    with Session() as db:
        db.get(Inspection, iid).status = InspectionStatus.SUBMITTED
        db.commit()
    started[0][1].code = 1
    a.tick(T0 + timedelta(seconds=2))
    assert _job(Session, job.id).status == AgentJobStatus.FAILED and len(started) == 1


def test_agent_knows_when_its_job_was_taken_over(Session):
    """A runner killed hard leaves its agent running; the agent must notice the takeover and leave the call."""
    from app.agent.runner import still_owner
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    old, _ = _runner(Session, "old")
    old.tick(T0)
    assert still_owner(Session, job.id, "old")
    new, _ = _runner(Session, "new")               # "old" is dead: no heartbeat for longer than the stale limit
    new.tick(T0 + timedelta(seconds=settings.agent_stale_seconds + 5))
    assert _job(Session, job.id).worker == "new"
    assert not still_owner(Session, job.id, "old") and still_owner(Session, job.id, "new")
    assert not still_owner(Session, 999999, "new")


def test_runner_tells_the_agent_its_job_and_owner(monkeypatch):
    from types import SimpleNamespace
    from app.agent import runner
    calls = []
    monkeypatch.setattr(runner.subprocess, "Popen", lambda args, cwd: calls.append(args) or SimpleNamespace(pid=1))
    runner.spawn_agent_process(SimpleNamespace(id=7, inspection_id=3, worker="host:42"))
    assert calls[0][-6:] == ["--inspection", "3", "--job", "7", "--runner", "host:42"]


def test_job_for_closed_inspection_is_cancelled(Session):
    iid = _inspection(Session, status=InspectionStatus.SUBMITTED)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    assert started == [] and _job(Session, job.id).status == AgentJobStatus.CANCELLED


def test_dead_runner_agents_are_restarted_elsewhere(Session, monkeypatch):
    monkeypatch.setattr(settings, "agent_stale_seconds", 60)
    monkeypatch.setattr(settings, "agent_max_attempts", 2)
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    dead, _ = _runner(Session, "dead")
    dead.tick(T0)                                   # runs it, then "crashes" (never ticks again)
    alive, started = _runner(Session, "alive")
    alive.tick(T0 + timedelta(seconds=30))          # still fresh: leave it alone
    assert started == []
    alive.tick(T0 + timedelta(seconds=90))          # silent too long: take it over and start it
    j = _job(Session, job.id)
    assert len(started) == 1 and j.worker == "alive" and j.attempts == 2 and "stopped - restarted" in j.error

    later, _ = _runner(Session, "later")            # "alive" dies too; attempts used up -> failed
    later.tick(T0 + timedelta(seconds=300))
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.FAILED and j.active_slot is None


def test_shutdown_hands_agents_back_for_restart(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    a.shutdown()
    assert started[0][1].terminated
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.REQUESTED and j.active_slot == iid and "shut down" in j.error
    b, started_b = _runner(Session, "b")
    b.tick(T0)
    assert len(started_b) == 1                      # the next runner picks it up


def test_concurrency_limit(Session, monkeypatch):
    monkeypatch.setattr(settings, "agent_max_concurrent", 2)
    ids = [_inspection(Session) for _ in range(3)]
    with Session() as db:
        for i in ids:
            request_agent(db, i, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    assert len(started) == 2
    with Session() as db:
        assert latest_job(db, ids[2]).status == AgentJobStatus.REQUESTED   # waits for a free slot


def test_agent_api_queues_one_job(client, monkeypatch):
    monkeypatch.setattr(settings, "livekit_url", "wss://example.invalid")
    monkeypatch.setattr(settings, "livekit_api_key", "key")
    monkeypatch.setattr(settings, "livekit_api_secret", "secret-that-is-long-enough-for-hs256-signing")
    admin, qc = login(client, "admin", "admin123"), login(client, "qc", "qc123")
    code = f"V-{uuid.uuid4().hex[:6]}"
    po = client.post("/api/pos", headers=admin, json={
        "po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": code, "article_number": "A", "style_number": "S",
        "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["M"]}).json()
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    vendor = login(client, name, "secret-pass-1")
    iid = client.post("/api/inspections", headers=vendor, json={"po_id": po["id"], "color_name": "NAVY",
                                                                  "size": "M"}).json()["id"]
    assert client.get(f"/api/inspections/{iid}/agent", headers=qc).json() == {"status": "not_started"}
    first = client.post(f"/api/inspections/{iid}/agent", headers=vendor).json()
    second = client.post(f"/api/inspections/{iid}/agent", headers=qc).json()
    assert first["status"] == "started" and second["status"] == "already_running" and first["job_id"] == second["job_id"]
    status = client.get(f"/api/inspections/{iid}/agent", headers=qc).json()
    assert status["status"] == "starting" and status["job_status"] == "requested"


def test_two_runners_taking_over_the_same_stale_job_start_one_agent(Session, monkeypatch):
    """The race seen on 2026-11-30: two runners saw the same abandoned job at the same moment and both started
    an agent. The takeover is now conditional, so the second one loses."""
    monkeypatch.setattr(settings, "agent_stale_seconds", 60)
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    dead, _ = _runner(Session, "dead")
    dead.tick(T0)                                              # runs it, then disappears
    later = T0 + timedelta(seconds=120)

    a, started_a = _runner(Session, "a")
    with Session() as db_a:                                    # A sees the stale job ...
        snapshot = db_a.get(AgentJob, job.id)
        assert snapshot.worker == "dead"
        b, started_b = _runner(Session, "b")
        b.tick(later)                                          # ... B takes it over and starts the agent first ...
        assert a._take_over(db_a, snapshot, True, later) is False   # ... A's takeover now matches nothing
    a.tick(later)
    j = _job(Session, job.id)
    assert len(started_b) == 1 and started_a == [] and j.worker == "b"


def test_runner_that_lost_its_job_stops_its_agent(Session):
    iid = _inspection(Session)
    with Session() as db:
        job, _ = request_agent(db, iid, None)
    a, started = _runner(Session, "a")
    a.tick(T0)
    with Session() as db:                                      # another runner owns it now
        db.get(AgentJob, job.id).worker = "b"
        db.commit()
    a.tick(T0 + timedelta(seconds=2))
    assert started[0][1].terminated and a.procs == {}
    started[0][1].code = 0
    a.tick(T0 + timedelta(seconds=4))
    j = _job(Session, job.id)
    assert j.status == AgentJobStatus.RUNNING and j.worker == "b"   # A did not mark B's job finished
