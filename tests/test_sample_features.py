"""Features of the approved sample read once from its photo, then each visual check compares the vendor's capture
with them one by one (user request 2026-12-03)."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg
from sqlalchemy.orm import sessionmaker

from app.checklist import BY_NO
from app.core.database import SessionLocal
from app.models import CheckStatus, ReferenceAsset
from app.services import jobs, sample_features, verification
from app.services.ai_vision import AIResult
from app.services.verification import CheckInputs, run_check

SAMPLE_TEXT = ("GARMENT: crop top\nCOLOR: white\nNECK: round\nSLEEVE: half sleeve\nPOCKETS: none\n"
               "PRINT: none\nCOLLAR: -\nFABRIC: knit rib\nWEIRD: x")


def test_parse_keeps_known_features_and_absent_ones():
    items = sample_features.parse(SAMPLE_TEXT)
    assert items == {"GARMENT": "crop top", "COLOR": "white", "NECK": "round", "SLEEVE": "half sleeve",
                     "POCKETS": "none", "PRINT": "none", "FABRIC": "knit rib"}   # '-' and unknown names dropped
    assert sample_features.parse("Print placement: left chest | Embroidery: none | POCKETS: none visible") == {
        "PRINT_PLACEMENT": "left chest", "EMBROIDERY": "none"}   # real Gemini answer 2026-12-03: "none visible"


def _upload_pps(client, monkeypatch):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)   # run the job by hand below
    vendor, po = own_vendor_and_po(client)
    qc = login(client, "qc", "qc123")
    r = client.post(f"/api/pos/{po['id']}/references", headers=qc, data={"kind": "pps", "color_name": po["color_name"]},
                    files={"file": ("pp.jpg", textured_jpeg(), "image/jpeg")})
    assert r.status_code == 201, r.text
    assert r.json()["features"] == {"status": "pending"}
    return vendor, qc, po, r.json()["id"]


def test_sample_photo_features_are_read_and_shown_to_qc(client, monkeypatch):
    vendor, qc, po, ref_id = _upload_pps(client, monkeypatch)
    calls = []
    monkeypatch.setattr(sample_features.settings, "ai_provider", "gemini")
    monkeypatch.setattr(sample_features, "get_provider", lambda: SimpleNamespace(
        analyze=lambda task: calls.append(task) or AIResult("pass", 0.9, SAMPLE_TEXT, "clear", [])))
    factory = sessionmaker(bind=SessionLocal.kw["bind"], expire_on_commit=False)
    out = sample_features.extract_now(factory, ref_id)
    assert out["status"] == "done" and out["items"]["NECK"] == "round"
    assert "APPROVED SAMPLE" in calls[0].frame_label and calls[0].reference is None

    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": "M"}).json()["id"]
    refs = client.get(f"/api/inspections/{iid}/references", headers=qc).json()["checks"]
    assert refs["7"][0]["features"] == {"GARMENT": "crop top", "NECK": "round", "SLEEVE": "half sleeve", "POCKETS": "none"}
    assert refs["11"][0]["features"] == {"PRINT": "none"}
    assert refs["12"][0]["features"] == {"FABRIC": "knit rib", "COLOR": "white"}


def test_without_ai_the_job_finishes_and_qc_can_read_again(client, monkeypatch):
    _, qc, po, ref_id = _upload_pps(client, monkeypatch)
    factory = sessionmaker(bind=SessionLocal.kw["bind"], expire_on_commit=False)
    assert sample_features.extract_now(factory, ref_id)["status"] == "no_ai"     # AI_PROVIDER=mock in tests
    r = client.post(f"/api/pos/{po['id']}/references/{ref_id}/features", headers=qc)
    assert r.status_code == 202 and r.json()["features"]["status"] == "pending"
    with SessionLocal() as db:
        assert db.get(ReferenceAsset, ref_id).features["status"] == "pending"


def _visual(monkeypatch, answer: str, verdict="pass", no=7):
    features = sample_features.for_check(SimpleNamespace(features={"items": sample_features.parse(SAMPLE_TEXT)}), no)
    monkeypatch.setattr(verification, "_sample_features", lambda db, insp, kind, check_no: features)
    monkeypatch.setattr(verification, "_reference", lambda db, insp, kind: b"ref")
    tasks = []
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(
        analyze=lambda task: tasks.append(task.instruction) or AIResult(verdict, 0.9, answer, "compared", [])))
    insp = SimpleNamespace(po=SimpleNamespace(packing_norms={}), size="M", color_name="WHITE")
    return run_check(None, insp, BY_NO[no], textured_jpeg(), CheckInputs()), tasks[0]


def test_a_different_feature_fails_with_both_values(monkeypatch):
    out, task = _visual(monkeypatch, "GARMENT: same\nNECK: different - V neck\nSLEEVE: same\nPOCKETS: not visible")
    assert "NECK: round" in task and "POCKETS: none" in task
    assert out.suggestion == CheckStatus.FAIL and out.status == CheckStatus.MANUAL_REVIEW   # AI suggests, QC decides
    assert "Neck: sample 'round', vendor 'V neck'" in out.reason
    assert out.expected.startswith("As per sample:") and "Neck round" in out.expected
    assert out.extracted["features_not_visible"] == ["Pockets"]


def test_all_features_same_passes_and_names_what_was_not_visible(monkeypatch):
    out, _ = _visual(monkeypatch, "GARMENT: same | NECK: same | SLEEVE: same | POCKETS: not visible")
    assert out.suggestion == CheckStatus.PASS and "Not visible on the capture: Pockets" in out.reason


def test_unsure_photo_is_not_failed_on_features(monkeypatch):
    out, _ = _visual(monkeypatch, "NECK: different - cannot tell", verdict="unsure")
    assert out.status == CheckStatus.MANUAL_REVIEW and out.suggestion is None


# ---------- check 1: a high pixel Delta-E alone never fails (phone test 2026-12-03) ----------

def _color(monkeypatch, verdict):
    from conftest import textured_jpeg as tj
    monkeypatch.setattr(verification, "_reference", lambda db, insp, kind: tj((90, 90, 80), seed=1))   # darker sample photo
    monkeypatch.setattr(verification.imaging, "lighting_issues", lambda frame: [])
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(
        analyze=lambda task: AIResult(verdict, 0.9, "off white", "same shade" if verdict == "pass" else "cream, not white", [])))
    insp = SimpleNamespace(po=SimpleNamespace(packing_norms={}), size="M", color_name="OFF_WHITE")
    return run_check(None, insp, BY_NO[1], tj((225, 222, 210)), CheckInputs())


def test_high_delta_e_but_same_shade_by_eye_is_not_failed(monkeypatch):
    out = _color(monkeypatch, "pass")
    assert out.extracted["delta_e"] > 6 and out.status == CheckStatus.MANUAL_REVIEW
    assert out.suggestion == CheckStatus.PASS and "mostly brightness" in out.reason


def test_high_delta_e_and_ai_sees_another_shade_suggests_fail(monkeypatch):
    out = _color(monkeypatch, "fail")
    assert out.suggestion == CheckStatus.FAIL and "cream" in out.reason


def test_high_delta_e_without_ai_goes_to_qc(monkeypatch):
    out = _color(monkeypatch, "unsure")
    assert out.status == CheckStatus.MANUAL_REVIEW and out.suggestion is None


def test_qc_sees_the_ai_suggestion_with_its_confidence(client, monkeypatch):
    """Phone test 2026-12-03: an un-ironed garment showed 'Review' + 'Confidence 92%' - read as 92% OK. The AI had said
    FAIL; the API now says so, and the confidence belongs to that verdict."""
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(
        analyze=lambda task: AIResult("fail", 0.92, "fold creases across both legs", "not pressed", ["creases"])))
    vendor, po = own_vendor_and_po(client)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": "M"}).json()["id"]
    r = client.post(f"/api/inspections/{iid}/checks/16/evidence", headers=vendor,
                    files={"frame": ("f.jpg", textured_jpeg(), "image/jpeg")})
    assert r.status_code == 200, r.text
    qc = login(client, "qc", "qc123")
    chk = next(c for c in client.get(f"/api/inspections/{iid}", headers=qc).json()["checks"] if c["check_no"] == 16)
    assert chk["status"] == "manual_review" and chk["ai_suggestion"] == "fail" and chk["confidence"] == 0.92


# ---------- check 16: Observed is the defects, never stray text read in the frame (phone test 2026-12-04) ----------

def _ironing(monkeypatch, verdict, text, defects):
    tasks = []
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(
        analyze=lambda task: tasks.append(task.instruction) or AIResult(verdict, 0.92, text, "checked", defects)))
    insp = SimpleNamespace(po=SimpleNamespace(packing_norms={}), size="M", color_name="OFF_WHITE")
    return run_check(None, insp, BY_NO[16], textured_jpeg(), CheckInputs()), tasks[0]


def test_ironing_shows_the_defects_not_text_read_on_a_paper(monkeypatch):
    out, task = _ironing(monkeypatch, "fail", "MEASUREMENT\nCOMMENT", ["wrinkles across the front panels"])
    assert out.observed == "wrinkles across the front panels"
    assert "ignore any text" in task and out.suggestion == CheckStatus.FAIL


def test_ironing_pass_without_defects_says_so(monkeypatch):
    out, _ = _ironing(monkeypatch, "pass", "PO 5100213434", [])
    assert out.observed == "No visible defects"
