"""One tag photo for checks 2, 3 and 6 (user request 2026-12-03): the barcode / price tag shown for check 2 also has
the PRODUCT (MC, check 3) and the barcode EAN (check 6), so the vendor shows it once."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg

from app.services import jobs, verification
from app.services.ai_vision import AIResult

EAN = "11110002"
TAG = (f"SIZE: M | INCH: 36 INCH | COLOR: NAVY BLUE | EAN: {EAN} | ARTICLE: 999000002 | SEASON: S26 | MRP: 325 | "
       "PRODUCT: LADIES KNITS CROP TOPHS")


def _setup(client, monkeypatch, decoded=(EAN,)):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: list(decoded))
    calls = []

    def analyze(task):
        calls.append(task.instruction)
        if "price / barcode tag" in task.instruction:          # check 2 reads the whole tag
            return AIResult("pass", 0.93, TAG, "read", [])
        return AIResult("pass", 0.9, f"999000002 NAVY BLUE M {EAN}", "read", [])   # check 6 reads the labels
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(analyze=analyze))
    vendor, po = own_vendor_and_po(client, mc="LADIES KNITS CROP TOPHS", barcode_number=EAN, taffeta_number=EAN,
                                   size_codes={"M": {"article_number": "999000002", "barcode_number": EAN,
                                                     "taffeta_number": EAN, "inch_size": "36 INCH", "mrp": "325",
                                                     "season": "S26", "product": "LADIES KNITS CROP TOPHS"}})
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": "M"}).json()["id"]
    return vendor, iid, calls


def _checks(client, iid):
    qc = login(client, "qc", "qc123")
    return {c["check_no"]: c for c in client.get(f"/api/inspections/{iid}", headers=qc).json()["checks"]}


def _capture(client, vendor, iid, no):
    r = client.post(f"/api/inspections/{iid}/checks/{no}/evidence", headers=vendor,
                    files={"frame": ("tag.jpg", textured_jpeg(), "image/jpeg")})
    assert r.status_code == 200, r.text
    return r.json()


def test_tag_photo_of_check_2_fills_checks_3_and_6(client, monkeypatch):
    vendor, iid, calls = _setup(client, monkeypatch)
    _capture(client, vendor, iid, 2)
    checks = _checks(client, iid)
    for no in (3, 6):
        assert checks[no]["status"] != "pending" and checks[no]["evidence_count"] == 1
        assert checks[no]["reason"].startswith("From the tag photo of check 2")
    assert "LADIES KNITS CROP TOPHS" in checks[3]["observed_value"] and checks[3]["ai_suggestion"] == "pass"
    assert checks[6]["status"] == "pass"                                       # barcode = PO EAN, decoded exactly
    assert not any("PRODUCT line" in c for c in calls)                         # check 3: no second AI call


def test_unclear_on_the_shared_photo_stays_pending(client, monkeypatch):
    vendor, iid, _ = _setup(client, monkeypatch, decoded=())                   # barcode not decodable on this photo
    _capture(client, vendor, iid, 2)
    checks = _checks(client, iid)
    assert checks[6]["status"] == "pending" and checks[6]["evidence_count"] == 0   # vendor is asked for it later
    assert checks[3]["status"] != "pending"


def test_a_check_already_captured_is_not_overwritten(client, monkeypatch):
    vendor, iid, _ = _setup(client, monkeypatch)
    _capture(client, vendor, iid, 3)
    before = _checks(client, iid)[3]
    _capture(client, vendor, iid, 2)
    after = _checks(client, iid)[3]
    assert after["evidence_ids"] == before["evidence_ids"] and not after["reason"].startswith("From the tag photo")
