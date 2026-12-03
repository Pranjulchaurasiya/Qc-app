"""QC resets a check (phone test 2026-12-03: a wrong photo was captured) - back to Pending so the vendor captures it
again; the old photos are kept in the audit trail, never deleted."""
import json

from conftest import login, own_vendor_and_po, textured_jpeg
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.database import SessionLocal
from app.models import CheckResult, Evidence
from app.services import rca


def _start(client):
    vendor, po = own_vendor_and_po(client)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": "NAVY BLUE", "size": "M"}).json()["id"]
    return vendor, iid


def _weigh(client, vendor, iid, grams):
    r = client.post(f"/api/inspections/{iid}/checks/8/evidence", headers=vendor,
                    files={"frame": ("f.jpg", textured_jpeg(), "image/jpeg")},
                    data={"measured": json.dumps({"weight_g": grams})})
    assert r.status_code == 200, r.text
    return r.json()


def _check(client, headers, iid, no=8):
    return next(c for c in client.get(f"/api/inspections/{iid}", headers=headers).json()["checks"] if c["check_no"] == no)


def test_reset_clears_the_check_and_keeps_the_old_photo(client):
    vendor, iid = _start(client)
    qc = login(client, "qc", "qc123")
    _weigh(client, vendor, iid, 300)                                     # wrong weight: Fail
    old_ids = _check(client, qc, iid)["evidence_ids"]
    assert client.post(f"/api/inspections/{iid}/checks/8/review", headers=qc,
                       json={"status": "fail", "comment": "too heavy", "corrective_action": "re-weigh"}).status_code == 200

    r = client.post(f"/api/inspections/{iid}/checks/8/reset", headers=qc, json={"reason": "scale not zeroed"})
    assert r.status_code == 200, r.text
    chk = _check(client, qc, iid)
    assert chk["status"] == "pending" and chk["evidence_ids"] == [] and chk["evidence_count"] == 0
    assert chk["reviewer_comment"] == "" and chk["corrective_action"] == "" and chk["reason"] == ""

    with SessionLocal() as db:                                           # nothing deleted: kept for the audit trail
        ev = db.get(Evidence, old_ids[0])
        assert ev.discarded_at is not None and ev.discard_reason == "scale not zeroed"
        before = ev.extracted["reset"]
        assert before["status_before"] == "fail" and before["reviewer_comment_before"] == "too heavy"
        assert before["by"] and before["reason"] == "scale not zeroed"
    img = client.get(f"/api/inspections/{iid}/evidence/{old_ids[0]}", headers=qc)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"   # QC can still look at it


def test_after_reset_a_good_capture_passes(client):
    """Without the reset, a check QC failed can only go to Manual Review on re-capture; the reset starts it over."""
    vendor, iid = _start(client)
    qc = login(client, "qc", "qc123")
    _weigh(client, vendor, iid, 300)
    client.post(f"/api/inspections/{iid}/checks/8/review", headers=qc, json={"status": "fail"})
    client.post(f"/api/inspections/{iid}/checks/8/reset", headers=qc)   # no body / reason is fine
    res = _weigh(client, vendor, iid, 205)
    assert res["status"] == "pass"
    assert len(_check(client, qc, iid)["evidence_ids"]) == 1           # only the new photo counts


def test_only_qc_resets_and_only_while_in_progress(client):
    vendor, iid = _start(client)
    qc = login(client, "qc", "qc123")
    assert client.post(f"/api/inspections/{iid}/checks/8/reset", headers=qc).status_code == 409   # still pending
    _weigh(client, vendor, iid, 205)
    assert client.post(f"/api/inspections/{iid}/checks/8/reset", headers=vendor).status_code == 403
    assert client.post(f"/api/inspections/{iid}/checks/99/reset", headers=qc).status_code == 404
    with SessionLocal() as db:                                           # submitted: QC decides, no more captures
        from app.models import Inspection
        db.get(Inspection, iid).status = "submitted"
        db.commit()
    r = client.post(f"/api/inspections/{iid}/checks/8/reset", headers=qc)
    assert r.status_code == 409 and "in progress" in r.json()["detail"]


def test_late_ai_cause_for_a_reset_photo_changes_nothing(client, monkeypatch):
    vendor, iid = _start(client)
    qc = login(client, "qc", "qc123")
    _weigh(client, vendor, iid, 300)
    ev_id = _check(client, qc, iid)["evidence_ids"][0]
    client.post(f"/api/inspections/{iid}/checks/8/reset", headers=qc)
    monkeypatch.setattr(rca, "get_provider", lambda: (_ for _ in ()).throw(AssertionError("AI must not be called")))
    assert rca.explain_now(sessionmaker(bind=SessionLocal.kw["bind"], expire_on_commit=False), ev_id) is None
    with SessionLocal() as db:
        chk = db.scalar(select(CheckResult).where(CheckResult.inspection_id == iid, CheckResult.check_no == 8))
        assert chk.status == "pending" and chk.corrective_action == ""
