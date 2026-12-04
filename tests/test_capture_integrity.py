"""Capture integrity (user request 2026-12-04): every photo of an inspection must show its session code, and the
garment must be the one shown at check 1 - so a vendor cannot show the label of one garment and the colour of another."""
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from conftest import login, own_vendor_and_po, textured_jpeg

from app.core.database import engine
from app.models import Evidence, Inspection
from app.services import integrity, jobs, verification
from app.services.ai_vision import AIResult

Session = sessionmaker(bind=engine, expire_on_commit=False)


def _start(client, monkeypatch, answer):
    """An inspection where the integrity AI answers `answer(code)` for every capture; jobs run when we say."""
    queued = []
    monkeypatch.setattr(jobs, "kick", lambda db, *js: queued.extend(j.id for j in js if j is not None))
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda task: AIResult("pass", 0.9, "ok", "ok", [])))
    seen = []

    def analyze(task):
        seen.append(task)
        return AIResult("pass", 0.9, answer(seen), "looked", [])
    monkeypatch.setattr(integrity, "get_provider", lambda: SimpleNamespace(analyze=analyze))
    vendor, po = own_vendor_and_po(client)
    insp = client.post("/api/inspections", headers=vendor,
                       json={"po_id": po["id"], "color_name": po["color_name"], "size": po["sizes"][0]}).json()

    def capture(no):
        r = client.post(f"/api/inspections/{insp['id']}/checks/{no}/evidence", headers=vendor,
                        files={"frame": ("f.jpg", textured_jpeg(), "image/jpeg")})
        assert r.status_code == 200, r.text
        while queued:
            jobs.run_one(Session, queued.pop(0))

    def check(no):
        qc = login(client, "qc", "qc123")
        full = client.get(f"/api/inspections/{insp['id']}", headers=qc).json()
        return next(c for c in full["checks"] if c["check_no"] == no)
    return insp, capture, check, seen


def test_new_inspection_gets_a_session_code(client, monkeypatch):
    insp, *_ = _start(client, monkeypatch, lambda seen: "CODE: none")
    assert len(insp["session_code"]) == integrity.CODE_LENGTH
    assert set(insp["session_code"]) <= set(integrity.ALPHABET)


def test_code_visible_and_same_garment_is_ok(client, monkeypatch):
    code = {}
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: f"CODE: {code['v']} | SAME_GARMENT: yes")
    code["v"] = insp["session_code"]
    capture(1)
    capture(4)
    assert check(1)["integrity"]["level"] == "ok" and check(1)["integrity"]["same_garment"] == "skipped"   # the anchor
    c4 = check(4)["integrity"]
    assert c4["level"] == "ok" and c4["code"] == "ok" and c4["same_garment"] == "yes"
    assert seen[0].reference is None and seen[1].reference is not None      # check 4 is compared with check 1's photo
    assert "check 1" in seen[1].reference_label


def test_missing_code_is_a_warning(client, monkeypatch):
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: "CODE: none")
    capture(1)
    r = check(1)["integrity"]
    assert r["level"] == "warn" and r["code"] == "missing" and insp["session_code"] in r["messages"][0]


def test_another_code_or_another_garment_is_an_alert(client, monkeypatch):
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: "CODE: ZZZZ | SAME_GARMENT: no")
    capture(1)
    capture(6)
    r = check(6)["integrity"]
    assert r["level"] == "alert" and r["code"] == "different" and r["same_garment"] == "no"
    assert len(r["messages"]) == 2 and "different garment" in r["messages"][1]
    assert check(6)["status"] != "fail"          # a flag for QC, never a verdict by itself


def test_one_misread_character_is_unclear_not_an_alert():
    assert integrity.judge_code("K7P4", "K7P4") == "ok"
    assert integrity.judge_code("K7P4", "code k7p4") == "ok"
    assert integrity.judge_code("K7P4", "K7R4") == "unclear"
    assert integrity.judge_code("K7P4", "AAAA") == "different"
    assert integrity.judge_code("K7P4", "none") == "missing"


def test_packing_list_photo_is_not_compared_with_the_garment(client, monkeypatch):
    code = {}
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: f"CODE: {code['v']}")
    code["v"] = insp["session_code"]
    capture(1)
    capture(14)
    assert seen[-1].reference is None and check(14)["integrity"]["same_garment"] == "skipped"


def test_autopilot_waits_for_qc_when_a_photo_is_flagged(client, monkeypatch):
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: "CODE: ZZZZ")
    capture(1)
    with Session() as db:
        row = db.get(Inspection, insp["id"])
        assert "check 1" in integrity.blocks_autopilot(row)
        ev = db.scalars(select(Evidence).order_by(Evidence.id.desc())).first()
        ev.extracted = {**ev.extracted, "integrity": {**ev.extracted["integrity"], "level": "ok"}}
        db.commit()
        db.refresh(row)
        assert integrity.blocks_autopilot(row) is None


def test_old_inspection_without_a_code_is_not_checked(client, monkeypatch):
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: "CODE: none")
    with Session() as db:
        db.get(Inspection, insp["id"]).session_code = ""
        db.commit()
    capture(1)
    assert seen == [] and check(1)["integrity"] is None
