"""Capture integrity (user request 2026-12-04 / 05): a vendor must not be able to show the label of one garment and
the colour of another, or a photo used before. Automatic - the vendor does nothing extra: every capture is compared
with the captures of other inspections (photo memory) and with the garment shown at check 1 (AI). A session code
on a slip is only asked for when SESSION_CODE_REQUIRED is on."""
import io
from types import SimpleNamespace

import numpy as np
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from conftest import login, own_vendor_and_po

from app.core.config import settings
from app.core.database import engine
from app.models import Evidence, Inspection
from app.services import integrity, jobs, verification
from app.services.ai_vision import AIResult

Session = sessionmaker(bind=engine, expire_on_commit=False)
_seed = iter(range(5000, 9000))   # every test photo is a different picture unless a test reuses one on purpose


def picture(seed: int) -> bytes:
    """A sharp photo with large shapes (random colour blocks + fine noise), like a real scene - pure noise has
    no shapes to recognise."""
    rng = np.random.default_rng(seed)
    blocks = np.kron(rng.integers(40, 215, (8, 8, 3)), np.ones((50, 50, 1)))
    arr = np.clip(blocks + rng.normal(0, 20, (400, 400, 3)), 0, 255).astype("uint8")
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _start(client, monkeypatch, answer, code_required=False):
    """An inspection where the integrity AI answers `answer(tasks)` for every capture; jobs run when we say."""
    monkeypatch.setattr(settings, "session_code_required", code_required)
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

    def capture(no, photo=None):
        r = client.post(f"/api/inspections/{insp['id']}/checks/{no}/evidence", headers=vendor,
                        files={"frame": ("f.jpg", photo or picture(next(_seed)), "image/jpeg")})
        assert r.status_code == 200, r.text
        while queued:
            jobs.run_one(Session, queued.pop(0))

    def check(no):
        qc = login(client, "qc", "qc123")
        full = client.get(f"/api/inspections/{insp['id']}", headers=qc).json()
        return next(c for c in full["checks"] if c["check_no"] == no)
    return insp, capture, check, seen


# ---- automatic: nothing for the vendor to do ---------------------------------------------------------------------

def test_no_slip_is_asked_for_by_default(client, monkeypatch):
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: yes")
    assert insp["session_code"] == ""                      # the page shows no code to write down
    capture(1)
    capture(4)
    assert len(seen) == 1                                  # check 1 is the anchor: nothing to ask the AI
    assert "slip" not in seen[0].instruction and "CODE" not in seen[0].instruction
    assert check(1)["integrity"] is None
    c4 = check(4)["integrity"]
    assert c4["level"] == "ok" and c4["same_garment"] == "yes" and c4["code"] == "skipped" and c4["messages"] == []
    assert seen[0].reference is not None and "check 1" in seen[0].reference_label   # compared with check 1's photo


def test_another_garment_is_an_alert(client, monkeypatch):
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: no")
    capture(1)
    capture(6)
    r = check(6)["integrity"]
    assert r["level"] == "alert" and r["same_garment"] == "no" and "different garment" in r["messages"][0]
    assert check(6)["status"] != "fail"          # a flag for QC, never a verdict by itself


def test_packing_list_photo_is_not_compared_with_the_garment(client, monkeypatch):
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: no")
    capture(1)
    capture(14)
    assert seen == [] and check(14)["integrity"] is None


def test_photo_used_in_another_inspection_is_flagged(client, monkeypatch):
    photo = picture(next(_seed))
    first, capture_a, check_a, _ = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: yes")
    capture_a(14, photo)
    assert check_a(14)["integrity"] is None                # first time this picture is seen
    _, capture_b, check_b, _ = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: yes")
    capture_b(14, photo)
    r = check_b(14)["integrity"]
    assert r["level"] == "alert" and r["reused"]["inspection_id"] == first["id"] and r["reused"]["check_no"] == 14
    assert f"inspection #{first['id']}" in r["messages"][0] and "reused" in r["messages"][0]


def test_retake_in_the_same_inspection_is_not_a_reused_photo(client, monkeypatch):
    photo = picture(next(_seed))
    _, capture, check, _ = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: yes")
    capture(14, photo)
    capture(15, photo)
    assert check(14)["integrity"] is None and check(15)["integrity"] is None


def test_signature_survives_resaving_but_differs_between_pictures():
    a, b = picture(1), picture(2)
    small = io.BytesIO()
    Image.open(io.BytesIO(a)).resize((300, 300)).save(small, "JPEG", quality=70)
    sig = integrity.photo_signature
    assert integrity._distance(sig(a), sig(small.getvalue())) <= integrity.REUSED_MAX_BITS
    assert integrity._distance(sig(a), sig(b)) > 3 * integrity.REUSED_MAX_BITS
    flat = io.BytesIO()
    Image.new("RGB", (200, 200), (240, 240, 240)).save(flat, "JPEG")
    assert sig(flat.getvalue()) is None and sig(b"not a picture") is None


def test_autopilot_waits_for_qc_when_a_photo_is_flagged(client, monkeypatch):
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: no")
    capture(1)
    capture(4)
    with Session() as db:
        row = db.get(Inspection, insp["id"])
        assert "check 4" in integrity.blocks_autopilot(row)
        ev = db.scalars(select(Evidence).order_by(Evidence.id.desc())).first()
        ev.extracted = {**ev.extracted, "integrity": {**ev.extracted["integrity"], "level": "ok"}}
        db.commit()
        db.refresh(row)
        assert integrity.blocks_autopilot(row) is None


# ---- optional: session code on a slip (SESSION_CODE_REQUIRED=true) -----------------------------------------------

def test_session_code_is_shown_and_checked_when_required(client, monkeypatch):
    code = {}
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: f"SAME_GARMENT: yes | CODE: {code['v']}",
                                        code_required=True)
    code["v"] = insp["session_code"]
    assert len(code["v"]) == integrity.CODE_LENGTH and set(code["v"]) <= set(integrity.ALPHABET)
    capture(1)
    capture(4)
    assert "slip" in seen[0].instruction and seen[0].reference is None      # check 1: only the code
    assert check(1)["integrity"]["code"] == "ok" and check(4)["integrity"]["level"] == "ok"


def test_missing_code_is_a_warning_and_another_code_an_alert(client, monkeypatch):
    answers = iter(["CODE: none", "SAME_GARMENT: yes | CODE: ZZZZ"])
    insp, capture, check, _ = _start(client, monkeypatch, lambda seen: next(answers), code_required=True)
    capture(1)
    capture(6)
    r1, r6 = check(1)["integrity"], check(6)["integrity"]
    assert r1["level"] == "warn" and r1["code"] == "missing" and insp["session_code"] in r1["messages"][0]
    assert r6["level"] == "alert" and r6["code"] == "different"


def test_one_misread_character_is_unclear_not_an_alert():
    assert integrity.judge_code("K7P4", "K7P4") == "ok"
    assert integrity.judge_code("K7P4", "code k7p4") == "ok"
    assert integrity.judge_code("K7P4", "K7R4") == "unclear"
    assert integrity.judge_code("K7P4", "AAAA") == "different"
    assert integrity.judge_code("K7P4", "none") == "missing"


# ---- label close-ups (user request 2026-12-07) --------------------------------------------------------------------

def test_label_with_no_fabric_visible_is_a_warning(client, monkeypatch):
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: unclear")
    capture(1)
    capture(6)
    r = check(6)["integrity"]
    assert r["level"] == "warn" and r["same_garment"] == "unclear" and "no fabric visible" in r["messages"][0]
    assert "close-up of a label" in seen[-1].instruction          # the AI is told to judge the fabric around it


def test_unclear_on_a_garment_check_stays_quiet(client, monkeypatch):
    insp, capture, check, seen = _start(client, monkeypatch, lambda seen: "SAME_GARMENT: unclear")
    capture(1)
    capture(11)                                                     # print: no label, "can't tell" is not flagged
    r = check(11)["integrity"]
    assert r["level"] == "ok" and r["messages"] == [] and "close-up of a label" not in seen[-1].instruction


def test_label_instructions_ask_for_some_of_the_garment():
    from app.checklist import BY_NO
    for no in integrity.LABEL_CHECKS:
        assert "with some of the garment around it" in BY_NO[no].instruction
