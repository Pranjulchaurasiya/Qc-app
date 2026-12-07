"""Code checks on the numbers the AI reads from the price tag (user request 2026-12-07): the barcode decoded from
the photo decides the EAN, a number one digit off the PO is a likely misread (show again, not Fail), a code of
another size is named, non-numbers are ignored, and the inch size in the SIZE box counts as the size."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg

from app.services import jobs, verification
from app.services.ai_vision import AIResult

EAN, EAN_L = "85086871", "85086868"
SIZES = {"M": {"article_number": "1121131624006", "barcode_number": EAN, "taffeta_number": EAN, "inch_size": "30 INCH",
               "mrp": "275", "season": "A26", "product": "LADIES CIGARETTE PANT"},
         "L": {"article_number": "1121131624003", "barcode_number": EAN_L, "taffeta_number": EAN_L, "inch_size": "32 INCH",
               "mrp": "275", "season": "A26", "product": "LADIES CIGARETTE PANT"}}


def tag(**over):
    f = {"SIZE": "M", "INCH": "30 INCH", "COLOR": "NAVY BLUE", "EAN": EAN, "ARTICLE": "1121131624006", "SEASON": "A26",
         "MRP": "275", "PRODUCT": "LADIES CIGARETTE PANT"}
    f.update(over)
    return " | ".join(f"{k}: {v}" for k, v in f.items())


def check2(client, monkeypatch, text, decoded=()):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: list(decoded))
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda task: AIResult("pass", 0.93, text, "read", [])))
    vendor, po = own_vendor_and_po(client, mc="LADIES CIGARETTE PANT", barcode_number=EAN, taffeta_number=EAN,
                                   size_codes=SIZES)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": "M"}).json()["id"]
    r = client.post(f"/api/inspections/{iid}/checks/2/evidence", headers=vendor,
                    files={"frame": ("t.jpg", textured_jpeg(), "image/jpeg")})
    assert r.status_code == 200, r.text
    qc = login(client, "qc", "qc123")
    return next(c for c in client.get(f"/api/inspections/{iid}", headers=qc).json()["checks"] if c["check_no"] == 2)


def test_one_digit_misread_is_shown_again_not_failed(client, monkeypatch):
    c = check2(client, monkeypatch, tag(EAN="85066871"))
    assert c["status"] == "manual_review" and c["ai_suggestion"] is None
    assert c["reason"].startswith("Reshow item: EAN read '85066871' is one character off the PO's '85086871'")


def test_barcode_on_the_photo_overrides_a_misread(client, monkeypatch):
    c = check2(client, monkeypatch, tag(EAN="85066871"), decoded=[EAN])
    assert c["ai_suggestion"] == "pass" and "EAN confirmed by the barcode itself" in c["reason"]
    assert "AI read EAN 85066871, the barcode itself says 85086871" in c["reason"]


def test_barcode_of_another_size_is_named(client, monkeypatch):
    c = check2(client, monkeypatch, tag(EAN=EAN_L), decoded=[EAN_L])
    assert c["ai_suggestion"] == "fail" and "is the code of size L, PO size is M" in c["reason"]


def test_another_product_still_fails(client, monkeypatch):
    c = check2(client, monkeypatch, tag(EAN="84561615"))
    assert c["ai_suggestion"] == "fail" and "EAN on tag '84561615', PO says '85086871'" in c["reason"]


def test_inch_size_in_the_size_box_and_non_numbers(client, monkeypatch):
    c = check2(client, monkeypatch, tag(SIZE="30 INCH", MRP="two seventy"))
    assert c["ai_suggestion"] == "pass" and "MRP 'two seventy' is not a number - ignored" in c["reason"]


def test_one_character_off_on_other_codes_is_a_misread_too(client, monkeypatch):
    c = check2(client, monkeypatch, tag(EAN="85066871", SEASON="A23"))     # blurry tag test 2026-12-07
    assert c["status"] == "manual_review" and c["reason"].startswith("Reshow item:")
    assert "Season read 'A23' is one character off the PO's 'A26'" in c["reason"]


def test_mrp_stays_strict(client, monkeypatch):
    c = check2(client, monkeypatch, tag(MRP="276"))
    assert c["ai_suggestion"] == "fail" and "MRP on tag '276'" in c["reason"]
