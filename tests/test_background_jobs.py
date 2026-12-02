"""Background jobs in the database (AI root cause, critical alerts): nothing is lost on a restart or crash, errors are
retried with back-off, a job is never run twice at the same time. Own temporary database file per test."""
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from conftest import login, own_vendor_and_po, textured_jpeg
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.database import Base
from app.models import BackgroundJob, CheckResult, Evidence, Inspection, JobStatus, PurchaseOrder, User, utcnow
from app.services import alerts, jobs, rca, verification
from app.services.ai_vision import AIResult, RCAResult
from app.services.evidence import record_evidence
from app.services.verification import CheckInputs

HOOK = "https://example.invalid/hook"


class FakeAI:
    def __init__(self):
        self.explained = 0

    def analyze(self, task):
        return AIResult("unsure", 0.0, "", "", [])

    def explain(self, failure):
        self.explained += 1
        return RCAResult("measurement_or_reading", "heavy fabric", "weight over target", "Re-weigh the lot", "", 0.5)


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def crash_before_run(monkeypatch):
    """The process dies right after saving the capture: the instant run never happens."""
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: None))


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    monkeypatch.setattr(alerts, "_post", lambda url, payload: calls.append((url, payload)))
    return calls


def _insp(db, *checks):
    user = User(username=f"v{uuid.uuid4().hex[:6]}", password_hash="x", role="vendor", vendor_code="V1")
    po = PurchaseOrder(po_number=f"P{uuid.uuid4().hex[:6]}", vendor_code="V1", article_number="A", style_number="S",
                       color_name="RED", mc="M", barcode_number="111", taffeta_number="222", sizes=["M"],
                       weight_target_g=200, weight_tolerance_g=10)
    db.add_all([user, po])
    db.flush()
    insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name="RED", size="M",
                      checks=[CheckResult(check_no=n) for n in checks])
    db.add(insp)
    db.commit()
    return insp


def _jobs(factory):
    with factory() as db:
        return db.scalars(select(BackgroundJob).order_by(BackgroundJob.id)).all()


def _set(factory, job_id, **values):
    with factory() as db:
        job = db.get(BackgroundJob, job_id)
        for k, v in values.items():
            setattr(job, k, v)
        db.commit()


def _alert_job(factory, **values):
    with factory() as db:
        job = jobs.enqueue(db, "alert", {"inspection_id": 1, "text": "QC ALERT"})
        db.commit()
    if values:
        _set(factory, job.id, **values)
    return job.id


def test_rca_saved_with_the_capture_runs_after_a_restart(factory, crash_before_run, monkeypatch):
    fake = FakeAI()
    monkeypatch.setattr(verification, "get_provider", lambda: fake)
    monkeypatch.setattr(rca, "get_provider", lambda: fake)
    with factory() as db:
        insp = _insp(db, 8)
        chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))   # rule-based fail
        chk_id = chk.id
    [job] = _jobs(factory)
    assert job.kind == "rca" and job.status == JobStatus.PENDING and fake.explained == 0   # saved, not run

    assert jobs.run_due(factory) == 1                       # the restarted server's first poll
    assert fake.explained == 1 and _jobs(factory)[0].status == JobStatus.DONE
    with factory() as db:
        chk = db.get(CheckResult, chk_id)
        assert chk.corrective_action == "AI suggestion: Re-weigh the lot"
        assert db.scalar(select(Evidence).where(Evidence.check_result_id == chk_id)).extracted["rca"]["likely_cause"]
    assert jobs.run_due(factory) == 0                       # done jobs are not run again


def test_critical_alert_saved_with_the_capture_is_sent_after_a_restart(factory, crash_before_run, sent, monkeypatch):
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    with factory() as db:
        record_evidence(db, _insp(db, 6), 6, textured_jpeg(), CheckInputs(codes=["999"]))   # wrong barcode: critical
    [job] = _jobs(factory)
    assert job.kind == "alert" and sent == []
    assert HOOK not in str(job.payload)                     # the webhook URL (a secret) is never stored
    jobs.run_due(factory)
    assert len(sent) == 1 and sent[0][0] == HOOK and sent[0][1]["check_no"] == 6


def test_webhook_down_is_retried_with_back_off(factory, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    tries = []

    def flaky(url, payload):
        tries.append(1)
        if len(tries) == 1:
            raise OSError("teams down")
    monkeypatch.setattr(alerts, "_post", flaky)
    job_id = _alert_job(factory)

    assert jobs.run_one(factory, job_id)
    [job] = _jobs(factory)
    assert job.status == JobStatus.PENDING and job.attempts == 1 and "teams down" in job.error
    assert job.run_after.replace(tzinfo=None) > utcnow().replace(tzinfo=None) + timedelta(seconds=20)
    assert jobs.run_due(factory) == 0 and len(tries) == 1   # not yet due

    _set(factory, job_id, run_after=utcnow() - timedelta(seconds=1))
    assert jobs.run_due(factory) == 1
    [job] = _jobs(factory)
    assert job.status == JobStatus.DONE and job.attempts == 2 and job.error == "" and len(tries) == 2


def test_gives_up_after_max_attempts(factory, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", HOOK)
    monkeypatch.setattr(settings, "job_max_attempts", 2)
    monkeypatch.setattr(alerts, "_post", lambda url, payload: (_ for _ in ()).throw(OSError("down")))
    job_id = _alert_job(factory)
    jobs.run_one(factory, job_id)
    _set(factory, job_id, run_after=utcnow() - timedelta(seconds=1))
    jobs.run_one(factory, job_id)
    [job] = _jobs(factory)
    assert job.status == JobStatus.FAILED and job.attempts == 2
    assert jobs.run_due(factory) == 0


def test_job_of_a_dead_process_is_taken_over_but_a_live_one_is_not(factory, sent, monkeypatch):
    long_ago = utcnow() - timedelta(seconds=settings.job_stale_seconds + 5)
    dead = _alert_job(factory, status=JobStatus.RUNNING, worker="old-host:1", started_at=long_ago, attempts=1)
    live = _alert_job(factory, status=JobStatus.RUNNING, worker="other-host:2", started_at=utcnow(), attempts=1)
    assert jobs.run_due(factory) == 1
    by_id = {j.id: j for j in _jobs(factory)}
    assert by_id[dead].status == JobStatus.DONE and by_id[dead].worker == jobs.WORKER and by_id[dead].attempts == 2
    assert by_id[live].status == JobStatus.RUNNING and by_id[live].worker == "other-host:2"
    assert len(sent) == 1


def test_dead_process_on_its_last_attempt_is_marked_failed(factory, monkeypatch):
    monkeypatch.setattr(settings, "job_max_attempts", 2)
    long_ago = utcnow() - timedelta(seconds=settings.job_stale_seconds + 5)
    _alert_job(factory, status=JobStatus.RUNNING, worker="old-host:1", started_at=long_ago, attempts=2)
    assert jobs.run_due(factory) == 0
    [job] = _jobs(factory)
    assert job.status == JobStatus.FAILED and "runner stopped" in job.error


def test_a_job_runs_only_once_at_a_time(factory, monkeypatch):
    """Two processes reach the same job: the one that loses the claim does nothing."""
    inner = []
    monkeypatch.setitem(jobs._HANDLERS, "probe",      # a second runner tries the same job while it runs
                        lambda f, payload: inner.append(jobs.run_one(f, payload["self"])))
    with factory() as db:
        job = jobs.enqueue(db, "probe", {})
        db.commit()
    _set(factory, job.id, payload={"self": job.id})
    assert jobs.run_one(factory, job.id) is True
    assert inner == [False] and _jobs(factory)[0].status == JobStatus.DONE and _jobs(factory)[0].attempts == 1


def test_unknown_kind_fails_at_once(factory):
    with factory() as db:
        job = jobs.enqueue(db, "no-such-kind", {})
        db.commit()
    jobs.run_one(factory, job.id)
    [job] = _jobs(factory)
    assert job.status == JobStatus.FAILED and "unknown job kind" in job.error


def test_alerts_off_at_run_time_finishes_without_sending(factory, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", "")
    monkeypatch.setattr(alerts, "_post", lambda *a: pytest.fail("must not send"))
    jobs.run_one(factory, _alert_job(factory))
    assert _jobs(factory)[0].status == JobStatus.DONE


def test_old_finished_jobs_are_deleted(factory):
    old = _alert_job(factory, status=JobStatus.DONE, finished_at=utcnow() - timedelta(days=jobs.KEEP_DONE_DAYS + 1))
    recent = _alert_job(factory, status=JobStatus.DONE, finished_at=utcnow())
    failed = _alert_job(factory, status=JobStatus.FAILED, finished_at=utcnow() - timedelta(days=30))
    jobs.run_due(factory)
    assert {j.id for j in _jobs(factory)} == {recent, failed}   # failed jobs stay for a look
    assert old not in {j.id for j in _jobs(factory)}


def test_qc_fail_on_critical_check_queues_and_sends_the_alert(client, sent, monkeypatch):
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    vendor, po = own_vendor_and_po(client)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": "NAVY BLUE", "size": "M"}).json()["id"]
    qc = login(client, "qc", "qc123")
    r = client.post(f"/api/inspections/{iid}/checks/6/review", headers=qc, json={"status": "fail", "comment": "wrong EAN"})
    assert r.status_code == 200, r.text
    assert len(sent) == 1 and sent[0][1]["inspection_id"] == iid and sent[0][1]["reason"] == "wrong EAN"
    client.post(f"/api/inspections/{iid}/checks/6/review", headers=qc, json={"status": "fail", "comment": "again"})
    assert len(sent) == 1                                   # already failed: no second alert
