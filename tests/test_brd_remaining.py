"""BRD gaps closed on 2026-11-30: supporting documents (4D), escalation of critical failures (4C / section 6),
vendor performance (Phase 4), BRD wording in AI instructions (section 3). Each test builds its own data."""
import io
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from conftest import login, textured_jpeg
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.checklist import BY_NO
from app.core.config import settings
from app.core.database import Base, SessionLocal
from app.models import CheckResult, CheckStatus, Inspection, InspectionStatus, PurchaseOrder, User
from app.services import alerts, jobs, vendor_performance, verification
from app.services.ai_vision import AIResult
from app.services.evidence import record_evidence
from app.services.verification import CheckInputs, run_check

PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"


def _uid(p):
    return f"{p}-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def vendor_inspection(client):
    """A PO, vendor user and started inspection of its own (no shared demo data)."""
    admin = login(client, "admin", "admin123")
    code = _uid("V")
    po = client.post("/api/pos", headers=admin, json={
        "po_number": _uid("PO"), "vendor_code": code, "article_number": "A", "style_number": "S",
        "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["M"]}).json()
    name = _uid("vendor")
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    vendor = login(client, name, "secret-pass-1")
    iid = client.post("/api/inspections", headers=vendor, json={"po_id": po["id"], "color_name": "NAVY",
                                                                  "size": "M"}).json()["id"]
    return iid, vendor


# ---------- 4D supporting documents ----------

def test_supporting_document_upload_download_and_report(client, vendor_inspection):
    iid, vendor = vendor_inspection
    qc = login(client, "qc", "qc123")
    r = client.post(f"/api/inspections/{iid}/checks/17/documents", headers=vendor, data={"note": "Board test report"},
                    files={"file": ("../carton test.pdf", PDF, "application/pdf")})
    assert r.status_code == 201, r.text
    doc = r.json()["documents"][0]
    assert doc["filename"] == "carton_test.pdf" and doc["note"] == "Board test report"

    got = client.get(f"/api/inspections/{iid}/documents/{doc['id']}", headers=qc)
    assert got.status_code == 200 and got.content == PDF and got.headers["content-type"] == "application/pdf"

    assert client.post(f"/api/inspections/{iid}/checks/17/documents", headers=vendor,
                       files={"file": ("x.exe", b"MZ\x90\x00 not allowed", "application/octet-stream")}).status_code == 415
    assert client.post(f"/api/inspections/{iid}/checks/17/documents", headers=vendor,
                       files={"file": ("photo.jpg", textured_jpeg(), "image/jpeg")}).status_code == 201

    other = login(client, "vendor1", "vendor123")   # another vendor's inspection is invisible
    assert client.get(f"/api/inspections/{iid}/documents/{doc['id']}", headers=other).status_code == 404

    sheet = load_workbook(io.BytesIO(client.get(f"/api/inspections/{iid}/report.xlsx", headers=qc).content))["Supporting documents"]
    assert "carton_test.pdf" in [c.value for row in sheet.iter_rows() for c in row]
    assert client.get(f"/api/inspections/{iid}/report.pdf", headers=qc).content.startswith(b"%PDF")

    with SessionLocal() as s:
        s.get(Inspection, iid).status = InspectionStatus.PASSED
        s.commit()
    assert client.post(f"/api/inspections/{iid}/checks/17/documents", headers=vendor,
                       files={"file": ("late.pdf", PDF, "application/pdf")}).status_code == 409


# ---------- section 3 wording in AI instructions ----------

def test_visual_checks_ask_for_the_brd_points(monkeypatch):
    tasks = {}
    def analyze(task):
        tasks[task.check_title] = task.instruction
        return AIResult("unsure", 0.0, "", "", [])
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(analyze=analyze))
    monkeypatch.setattr(verification, "_reference", lambda db, insp, kind: b"ref")
    insp = SimpleNamespace(po=SimpleNamespace(packing_norms={}), size="M", color_name="NAVY")
    for no in (4, 7, 11, 12, 13):
        run_check(None, insp, BY_NO[no], textured_jpeg(), CheckInputs())
    assert "stitching" in tasks[BY_NO[13].title]
    assert "texture" in tasks[BY_NO[12].title] and "hand-feel" in tasks[BY_NO[12].title]
    assert "buttons" in tasks[BY_NO[7].title]
    assert "branding" in tasks[BY_NO[4].title]


# ---------- 4C escalation ----------

@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(settings, "alert_webhook_url", "https://example.invalid/hook")
    monkeypatch.setattr(alerts, "_post", lambda url, payload: calls.append(payload))
    monkeypatch.setattr(jobs.threading, "Thread",
                        lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    return calls


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _insp(db, vendor="V1", **po_kw):
    user = User(username=_uid("u"), password_hash="x", role="vendor", vendor_code=vendor)
    po = PurchaseOrder(po_number=_uid("P"), vendor_code=vendor, article_number="A", style_number="S", color_name="RED",
                       mc="M", barcode_number="111", taffeta_number="222", sizes=["M"], **po_kw)
    db.add_all([user, po])
    db.flush()
    insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name="RED", size="M",
                      checks=[CheckResult(check_no=n) for n in range(1, 21)])
    db.add(insp)
    db.commit()
    return insp


def test_critical_failure_is_escalated_once(db, sent, monkeypatch):
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    insp = _insp(db)
    record_evidence(db, insp, 6, textured_jpeg(), CheckInputs(codes=["999"]))   # wrong barcode: critical Fail
    assert len(sent) == 1 and sent[0]["check_no"] == 6 and "QC ALERT" in sent[0]["text"]
    record_evidence(db, insp, 6, textured_jpeg(), CheckInputs(codes=["998"]))   # still failing: no repeat
    assert len(sent) == 1
    record_evidence(db, insp, 8, textured_jpeg(), CheckInputs(measured={"weight_g": 1}))   # non-critical: no alert
    assert len(sent) == 1


def test_no_webhook_means_no_message(db, monkeypatch):
    monkeypatch.setattr(settings, "alert_webhook_url", "")
    assert alerts.notify_critical(db, _insp(db), 6, "x") is None


def test_alert_list_shows_critical_and_waiting(db):
    insp = _insp(db)
    insp.checks[5].status = CheckStatus.FAIL          # check 6, critical
    other = _insp(db)
    other.status, other.submitted_at = InspectionStatus.SUBMITTED, datetime.now(timezone.utc) - timedelta(hours=5)
    other.checks[11].status = CheckStatus.MANUAL_REVIEW
    db.commit()
    out = alerts.open_alerts(db)
    assert out["counts"] == {"critical_failures": 1, "waiting_for_decision": 1}
    assert out["critical_failures"][0]["critical_checks"][0]["check_no"] == 6
    assert out["waiting_for_decision"][0]["open_reviews"] == 1 and out["waiting_for_decision"][0]["waiting_hours"] >= 5


def test_qc_review_fail_on_critical_check_is_escalated(client, sent, vendor_inspection):
    iid, vendor = vendor_inspection
    qc = login(client, "qc", "qc123")
    r = client.post(f"/api/inspections/{iid}/checks/11/review", headers=qc,
                    json={"status": "fail", "comment": "print smudged"})
    assert r.status_code == 200 and sent and sent[-1]["check_no"] == 11 and sent[-1]["reason"] == "print smudged"
    assert client.get("/api/dashboard/alerts", headers=qc).status_code == 200
    assert client.get("/api/dashboard/alerts", headers=vendor).status_code == 403


# ---------- Phase 4 vendor performance ----------

def _decided(db, vendor, status, days_ago=1, parent=None, failed=()):
    insp = _insp(db, vendor=vendor)
    insp.status, insp.decided_at, insp.parent_inspection_id = status, datetime.now(timezone.utc) - timedelta(days=days_ago), parent
    for n in failed:
        insp.checks[n - 1].status = CheckStatus.FAIL
    db.commit()
    return insp


def test_vendor_performance(db):
    first_fail = _decided(db, "VA", InspectionStatus.REINSPECTION, failed=(6, 8))
    _decided(db, "VA", InspectionStatus.PASSED, parent=first_fail.id)                 # passed only on reinspection
    _decided(db, "VA", InspectionStatus.FAILED, failed=(8,))
    _decided(db, "VB", InspectionStatus.PASSED)
    _decided(db, "VB", InspectionStatus.PASSED, days_ago=45)
    _decided(db, "VB", InspectionStatus.FAILED, days_ago=40, failed=(14,))

    rows = vendor_performance.report(db)
    assert [r["vendor_code"] for r in rows] == ["VA", "VB"]          # weakest first
    va, vb = rows
    assert va["decided"] == 3 and va["pass_rate"] == 0.333 and va["first_time_right"] == 0.0
    assert va["inspections_with_critical_failure"] == 1
    assert va["top_failing_checks"][0] == {"check_no": 8, "title": BY_NO[8].title, "fails": 2}
    assert vb["pass_rate"] == 0.667 and vb["pass_rate_last_30_days"] == 1.0 and vb["pass_rate_previous_30_days"] == 0.5
    assert vb["trend"] == "improving" and va["trend"] is None        # no older data for VA


def test_vendor_performance_endpoint(client):
    qc, vendor = login(client, "qc", "qc123"), login(client, "vendor1", "vendor123")
    assert isinstance(client.get("/api/dashboard/vendor-performance?days=90", headers=qc).json(), list)
    assert client.get("/api/dashboard/vendor-performance", headers=vendor).status_code == 403
