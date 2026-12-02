"""AI root cause + suggestion on the first failure (senior's decision). Uses its own temporary database file
(the background RCA call opens its own session) and fake AI providers."""
import uuid
from types import SimpleNamespace

import pytest
from conftest import login, textured_jpeg
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.database import Base
from app.models import CheckResult, CheckStatus, Evidence, Inspection, PurchaseOrder, User
from app.services import ai_vision, jobs, rca, verification
from app.services.ai_vision import AIResult, RCAResult
from app.services.evidence import record_evidence
from app.services.verification import CheckInputs


class FakeAI:
    """Judges photos with a fixed answer and explains failures, recording what it was given."""

    def __init__(self, result=None):
        self.result = result or AIResult("unsure", 0.0, "", "", [])
        self.explained = []

    def analyze(self, task):
        return self.result

    def explain(self, failure):
        self.explained.append(failure)
        return RCAResult("measurement_or_reading", f"heavy by {len(failure.attempts)} attempt(s)", "weight over target",
                         "Check the fabric lot and re-weigh", "Verify GSM (check 10)", 0.4)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'rca.db').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))  # run now
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        yield s
    engine.dispose()


def _insp(db, *checks):
    user = User(username=f"v{uuid.uuid4().hex[:6]}", password_hash="x", role="vendor", vendor_code="V1")
    po = PurchaseOrder(po_number=f"P{uuid.uuid4().hex[:6]}", vendor_code="V1", article_number="A", style_number="S",
                       color_name="RED", mc="M", barcode_number="1", taffeta_number="2", sizes=["M"],
                       weight_target_g=200, weight_tolerance_g=10)
    db.add_all([user, po])
    db.flush()
    insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name="RED", size="M",
                      checks=[CheckResult(check_no=n) for n in checks])
    db.add(insp)
    db.commit()
    return insp


def _use(monkeypatch, fake):
    monkeypatch.setattr(verification, "get_provider", lambda: fake)
    monkeypatch.setattr(rca, "get_provider", lambda: fake)
    monkeypatch.setattr(verification, "_reference", lambda db, insp, kind: b"ref")


def test_ai_check_failure_gets_cause_from_the_same_call(db, monkeypatch):
    fake = FakeAI(AIResult("fail", 0.92, "", "print shifted", ["print 2 cm low"], "production_defect",
                           "Print screen misaligned", "Re-align the screen and re-print the lot"))
    _use(monkeypatch, fake)
    insp = _insp(db, 11)
    chk = record_evidence(db, insp, 11, textured_jpeg(), CheckInputs())
    assert chk.status == CheckStatus.MANUAL_REVIEW            # AI only suggests (AI_AUTO_DECIDE=false) ...
    cause = chk.evidence[-1].extracted["rca"]                 # ... but the cause comes on the first failure
    assert cause["source"] == "same_call" and cause["cause_category"] == "production_defect"
    assert chk.corrective_action == "AI suggestion: Re-align the screen and re-print the lot"
    assert fake.explained == []                               # no extra AI call


def test_rule_based_failure_gets_one_rca_call_with_history(db, monkeypatch):
    fake = FakeAI()
    _use(monkeypatch, fake)
    insp = _insp(db, 8)
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))
    db.expire_all()
    ev = db.get(Evidence, chk.evidence[-1].id)
    assert ev.extracted["rca"]["source"] == "rca_call" and ev.extracted["rca"]["likely_cause"] == "heavy by 1 attempt(s)"
    assert db.get(CheckResult, chk.id).corrective_action == "AI suggestion: Check the fabric lot and re-weigh"
    first = fake.explained[0]
    assert first.expected and first.observed == "weight_g 300" and first.po["weight"] == [200, 10]

    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 290}))   # fails again
    assert len(fake.explained) == 2 and len(fake.explained[1].attempts) == 2                 # sees both attempts


def test_qc_text_is_never_overwritten(db, monkeypatch):
    _use(monkeypatch, FakeAI())
    insp = _insp(db, 8)
    insp.checks[0].corrective_action = "QC: replace the fabric"
    db.commit()
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))
    db.expire_all()
    assert db.get(CheckResult, chk.id).corrective_action == "QC: replace the fabric"


def test_no_rca_when_passed_or_no_ai(db, monkeypatch):
    fake = FakeAI()
    _use(monkeypatch, fake)
    insp = _insp(db, 8)
    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 205}))   # pass
    assert fake.explained == []
    mock = ai_vision.MockProvider()
    monkeypatch.setattr(verification, "get_provider", lambda: mock)
    monkeypatch.setattr(rca, "get_provider", lambda: mock)
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))   # fail, no AI
    assert "rca" not in chk.evidence[-1].extracted and chk.corrective_action == ""


def test_pass_after_fail_drops_the_ai_suggestion(db, monkeypatch):
    """Seen on the real test (2026-12-01): chest failed, the next reading passed, and the RCA answer arrived after
    the pass - the passed check still showed 'AI suggestion: ...'."""
    _use(monkeypatch, FakeAI())
    waiting = []
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: waiting.append(lambda: target(*args))))
    insp = _insp(db, 8)
    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))   # fail: RCA starts
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 205}))  # pass
    waiting[0]()                                                                               # late RCA answer
    db.expire_all()
    chk = db.get(CheckResult, chk.id)
    assert chk.status == CheckStatus.PASS and chk.corrective_action == ""
    assert "rca" in chk.evidence[0].extracted                       # the cause is kept on the failed capture


def test_new_capture_clears_old_ai_suggestion_but_keeps_qc_text(db, monkeypatch):
    _use(monkeypatch, FakeAI())
    insp = _insp(db, 8)
    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))   # fail + suggestion
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 205}))
    assert chk.corrective_action == ""
    chk.corrective_action = "QC: replace the fabric"
    db.commit()
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 205}))
    assert chk.corrective_action == "QC: replace the fabric"


def test_rca_can_be_switched_off(db, monkeypatch):
    fake = FakeAI()
    _use(monkeypatch, fake)
    monkeypatch.setattr(settings, "ai_rca_enabled", False)
    insp = _insp(db, 8)
    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 300}))
    assert fake.explained == []


def test_claude_answer_format_asks_for_cause_fields():
    assert {"cause_category", "likely_cause", "suggestion"} <= set(ai_vision._SCHEMA["required"])
    assert "" in ai_vision._SCHEMA["properties"]["cause_category"]["enum"]           # empty when not a fail
    assert ai_vision._RCA_SCHEMA["properties"]["cause_category"]["enum"] == ai_vision.CAUSES


def test_api_shows_rca_on_detail_not_list(client):
    admin = login(client, "admin", "admin123")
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
    detail = client.get(f"/api/inspections/{iid}", headers=vendor).json()
    assert all("ai_rca" in c for c in detail["checks"])
    listed = next(i for i in client.get("/api/inspections", headers=vendor).json() if i["id"] == iid)
    assert all(c["ai_rca"] is None for c in listed["checks"])
