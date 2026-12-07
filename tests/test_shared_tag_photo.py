"""One tag photo for checks 2 and 3 (user request 2026-12-03): the price tag shown for check 2 also has the PRODUCT
(MC, check 3), so the vendor shows it once. Check 6 (BRD 4B, 2026-12-04) is not filled from the price tag: the vendor
shows the taffeta label, which is compared with the PO and with the price tag read at check 2."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg

from app.services import jobs, verification
from app.services.ai_vision import AIResult

EAN = "11110002"
TAG = (f"SIZE: M | INCH: 36 INCH | COLOR: NAVY BLUE | EAN: {EAN} | ARTICLE: 999000002 | SEASON: S26 | MRP: 325 | "
       "PRODUCT: LADIES KNITS CROP TOPHS")


def _setup(client, monkeypatch, decoded=(EAN,), labels=f"999000002 NAVY BLUE M {EAN} | TAFFETA_LABEL: yes", tag=TAG):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: list(decoded))
    calls = []

    def analyze(task):
        calls.append(task.instruction)
        if "price / barcode tag" in task.instruction:          # check 2 reads the whole tag
            return AIResult("pass", 0.93, tag, "read", [])
        return AIResult("pass", 0.9, labels, "read", [])                       # check 6 reads the taffeta label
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


def test_tag_photo_of_check_2_fills_check_3_but_not_6(client, monkeypatch):
    vendor, iid, calls = _setup(client, monkeypatch)
    _capture(client, vendor, iid, 2)
    checks = _checks(client, iid)
    assert checks[3]["status"] != "pending" and checks[3]["evidence_count"] == 1
    assert checks[3]["reason"].startswith("From the tag photo of check 2")
    assert "LADIES KNITS CROP TOPHS" in checks[3]["observed_value"] and checks[3]["ai_suggestion"] == "pass"
    assert not any("PRODUCT line" in c for c in calls)                         # check 3: no second AI call
    assert checks[6]["status"] == "pending" and checks[6]["evidence_count"] == 0   # BRD 4B: taffeta label shown itself


def test_taffeta_label_at_check_6_is_compared_with_the_price_tag(client, monkeypatch):
    vendor, iid, _ = _setup(client, monkeypatch)
    _capture(client, vendor, iid, 2)
    _capture(client, vendor, iid, 6)
    c6 = _checks(client, iid)[6]
    assert c6["status"] == "pass" and f"price tag EAN {EAN} at check 2 is the same" in c6["reason"]


def test_price_tag_shown_again_at_check_6_asks_for_the_taffeta_label(client, monkeypatch):
    vendor, iid, _ = _setup(client, monkeypatch, labels=f"{EAN} NAVY BLUE M 325 | TAFFETA_LABEL: no")
    _capture(client, vendor, iid, 2)
    _capture(client, vendor, iid, 6)
    c6 = _checks(client, iid)[6]
    assert c6["status"] == "manual_review" and c6["reason"].startswith("Reshow item: show the taffeta label")


def test_price_tag_ean_differs_so_the_labels_do_not_match(client, monkeypatch):
    # no barcode decoded from the photos (a decoded barcode would override the AI's reading, 2026-12-07), and a
    # number several digits off the PO (one digit off is treated as a misread and shown again)
    vendor, iid, _ = _setup(client, monkeypatch, decoded=(), tag=TAG.replace(EAN, "22229999"))
    _capture(client, vendor, iid, 2)
    _capture(client, vendor, iid, 6)
    c6 = _checks(client, iid)[6]
    assert c6["status"] == "manual_review" and "Labels do not match: price tag EAN 22229999" in c6["reason"]


def test_a_check_already_captured_is_not_overwritten(client, monkeypatch):
    vendor, iid, _ = _setup(client, monkeypatch)
    _capture(client, vendor, iid, 3)
    before = _checks(client, iid)[3]
    _capture(client, vendor, iid, 2)
    after = _checks(client, iid)[3]
    assert after["evidence_ids"] == before["evidence_ids"] and not after["reason"].startswith("From the tag photo")
