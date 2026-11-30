"""Pilot report (AI-vs-QC agreement per check) and per-check auto-decide (BRD section 10).
Each test builds its own data, so test order does not matter."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from conftest import login, textured_jpeg
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.checklist import BY_NO
from app.core.config import settings
from app.core.database import Base
from app.models import CheckResult, CheckStatus, Evidence, Inspection, PurchaseOrder, User
from app.services import pilot, verification
from app.services.ai_vision import AIResult
from app.services.verification import CheckInputs, run_check


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _inspection(db):
    vendor = User(username=f"v{uuid.uuid4().hex[:6]}", password_hash="x", role="vendor", vendor_code="V1")
    po = PurchaseOrder(po_number=f"P{uuid.uuid4().hex[:6]}", vendor_code="V1", article_number="A", style_number="S",
                       color_name="RED", mc="M", barcode_number="1", taffeta_number="2", sizes=["M"])
    db.add_all([vendor, po])
    db.flush()
    insp = Inspection(po_id=po.id, vendor_user_id=vendor.id, color_name="RED", size="M")
    db.add(insp)
    db.flush()
    return insp, vendor.id


def _reviewed(db, insp, reviewer, check_no, suggestion, qc_status, ai=True, old=False):
    outcome = {"status": "manual_review", "reason": "x"} if old else \
        {"status": "manual_review", "suggestion": suggestion, "ai_decided": ai, "reason": "x"}
    chk = CheckResult(check_no=check_no, status=qc_status, reviewer_id=reviewer,
                      evidence=[Evidence(file_path="f.jpg", extracted={"outcome": outcome},
                                         captured_at=datetime.now(timezone.utc) - timedelta(minutes=5))])
    insp.checks.append(chk)


def test_agreement_counts_per_check(db, monkeypatch):
    monkeypatch.setattr(settings, "pilot_min_samples", 2)
    insp, qc = _inspection(db)
    _reviewed(db, insp, qc, 7, "pass", "pass")
    _reviewed(db, insp, qc, 7, "pass", "pass")
    _reviewed(db, insp, qc, 11, "pass", "fail")              # missed defect
    _reviewed(db, insp, qc, 11, "fail", "fail")
    _reviewed(db, insp, qc, 11, "fail", "pass")
    _reviewed(db, insp, qc, 12, None, "pass")                # system had no Pass / Fail
    _reviewed(db, insp, qc, 13, None, "pass", old=True)      # captured before suggestions were stored: ignored
    db.commit()

    report = pilot.agreement(db)
    rows = {r["check_no"]: r for r in report["checks"]}
    assert len(report["checks"]) == 20
    assert rows[7]["compared"] == 2 and rows[7]["agreement"] == 1.0 and rows[7]["ready_for_auto_decide"]
    assert rows[11]["compared"] == 3 and rows[11]["system_pass_qc_fail"] == 1 and rows[11]["system_fail_qc_pass"] == 1
    assert not rows[11]["ready_for_auto_decide"]             # one missed defect is enough to block it
    assert rows[12]["system_unsure"] == 1 and rows[12]["compared"] == 0
    assert rows[13]["compared"] == 0 and rows[13]["system_unsure"] == 0
    assert report["ready_checks"] == [7]
    assert report["overall"] == {"compared": 5, "agreed": 3, "agreement": 0.6}


def test_not_ready_without_enough_samples(db):
    insp, qc = _inspection(db)
    _reviewed(db, insp, qc, 7, "pass", "pass")
    db.commit()
    row = next(r for r in pilot.agreement(db)["checks"] if r["check_no"] == 7)
    assert row["agreement"] == 1.0 and not row["ready_for_auto_decide"]   # 1 sample < PILOT_MIN_SAMPLES (30)


@pytest.fixture
def ai_pass(monkeypatch):
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda t: AIResult("pass", 0.95, "ok", "looks right", [])))
    monkeypatch.setattr(verification, "_reference", lambda db, insp, kind: b"ref")


INSP = SimpleNamespace(po=SimpleNamespace(), size="M", color_name="NAVY")


def test_auto_decide_can_be_switched_on_per_check(ai_pass, monkeypatch):
    monkeypatch.setattr(settings, "ai_auto_decide_checks", "7, 12")
    out7 = run_check(None, INSP, BY_NO[7], textured_jpeg(), CheckInputs())
    out11 = run_check(None, INSP, BY_NO[11], textured_jpeg(), CheckInputs())
    assert out7.status == CheckStatus.PASS                     # switched on after the pilot
    assert out11.status == CheckStatus.MANUAL_REVIEW and out11.reason.startswith("AI suggests PASS")
    assert out11.suggestion == CheckStatus.PASS and out7.suggestion == CheckStatus.PASS   # kept for the report


def test_rule_based_result_is_also_a_suggestion_for_the_report():
    po = SimpleNamespace(weight_target_g=200, weight_tolerance_g=10)
    out = run_check(None, SimpleNamespace(po=po, size="M"), BY_NO[8], textured_jpeg(), CheckInputs(measured={"weight_g": 250}))
    assert out.status == CheckStatus.FAIL and out.suggestion == CheckStatus.FAIL


def test_agreement_endpoint(client):
    qc, vendor = login(client, "qc", "qc123"), login(client, "vendor1", "vendor123")
    r = client.get("/api/dashboard/ai-agreement?days=30", headers=qc)
    assert r.status_code == 200 and len(r.json()["checks"]) == 20 and "ready_checks" in r.json()
    assert client.get("/api/dashboard/ai-agreement", headers=vendor).status_code == 403


def test_real_capture_and_review_flow_into_the_report(db):
    from app.services.evidence import record_evidence
    insp, qc = _inspection(db)
    insp.po.weight_target_g, insp.po.weight_tolerance_g = 200, 10
    insp.checks.append(CheckResult(check_no=8))
    db.commit()
    chk = record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 205}))   # system: Pass
    chk.status, chk.reviewer_id = CheckStatus.FAIL, qc                                                # QC: Fail
    db.commit()
    row = next(r for r in pilot.agreement(db)["checks"] if r["check_no"] == 8)
    assert row["compared"] == 1 and row["system_pass_qc_fail"] == 1 and row["ai_judged"] == 0   # rule-based check
