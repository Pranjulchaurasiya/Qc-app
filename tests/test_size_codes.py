"""Per-size article / barcode / taffeta (real PO 5100192172, design 8040: each size has its own article and EAN).
Before: one barcode per PO, so an S / L / XL / XXL inspection of that PO failed check 6 although the tag was right."""
import uuid
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import login
from PIL import Image

from app.checklist import BY_NO
from app.services import po_data
from app.services.verification import CheckInputs, run_check

CODES = {"S": {"article_number": "1122111417001", "barcode_number": "84693766", "taffeta_number": "84693766"},
         "M": {"article_number": "1122111417002", "barcode_number": "84693767", "taffeta_number": "84693767"},
         "L": {"article_number": "1122111417003", "barcode_number": "84693768", "taffeta_number": "84693768"}}


def _po_body(**kw):
    return {"po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": f"V-{uuid.uuid4().hex[:6]}",
            "article_number": "1122111417002", "style_number": "8040", "color_name": "ALMOND BROWN", "mc": "N/A",
            "barcode_number": "84693767", "taffeta_number": "84693767", "sizes": ["S", "M", "L"]} | kw


def test_codes_for_uses_the_size_then_the_po():
    po = SimpleNamespace(article_number="A-PO", barcode_number="B-PO", taffeta_number="T-PO",
                         size_codes={"L": {"barcode_number": "B-L"}})
    assert po_data.codes_for(po, "L") == po_data.SizeCodes("A-PO", "B-L", "T-PO")   # only what the size overrides
    assert po_data.codes_for(po, "M") == po_data.SizeCodes("A-PO", "B-PO", "T-PO")   # size not listed: PO values


def test_po_api_stores_and_validates_size_codes(client):
    admin = login(client, "admin", "admin123")
    r = client.post("/api/pos", headers=admin, json=_po_body(size_codes=CODES))
    assert r.status_code == 201, r.text
    po = r.json()
    assert po["size_codes"]["L"]["barcode_number"] == "84693768"
    assert client.get(f"/api/pos/{po['id']}", headers=admin).json()["size_codes"] == CODES
    bad = [{"XL": {"barcode_number": "1"}},                    # size not on the PO
           {"S": {"ean": "1"}},                                # unknown field
           {"S": {"barcode_number": "  "}},                    # empty
           {"S": {}}]
    for codes in bad:
        assert client.post("/api/pos", headers=admin, json=_po_body(size_codes=codes)).status_code == 422, codes
    url = f"/api/pos/{po['id']}"
    assert client.patch(url, headers=admin, json={"size_codes": {"S": {"barcode_number": "84693766"}}}).status_code == 200
    assert client.patch(url, headers=admin, json={"sizes": ["M", "L"]}).status_code == 422   # S still has codes
    assert client.patch(url, headers=admin, json={"sizes": ["M", "L"], "size_codes": {}}).json()["sizes"] == ["M", "L"]


def test_inspection_shows_the_article_of_its_size(client):
    admin = login(client, "admin", "admin123")
    body = _po_body(size_codes=CODES)
    po = client.post("/api/pos", headers=admin, json=body).json()
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": body["vendor_code"]})
    vendor = login(client, name, "secret-pass-1")
    insp = client.post("/api/inspections", headers=vendor,
                       json={"po_id": po["id"], "color_name": "ALMOND BROWN", "size": "L"}).json()
    assert insp["article_number"] == "1122111417003"
    assert client.get(f"/api/inspections/{insp['id']}/report.xlsx", headers=vendor).status_code == 200


def _code128(text):
    zxingcpp = pytest.importorskip("zxingcpp")
    code = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.Code128).to_image(scale=3)   # V2 tags: Code 128
    img = Image.new("RGB", (640, 480), "white")
    img.paste(Image.fromarray(np.asarray(code)).convert("RGB"), (150, 150))
    return img


def _jpeg(img):
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize("size, shown, fails", [("L", "84693768", False),   # L tag on the L order: right
                                                 ("L", "84693767", True),    # M tag on the L order: caught
                                                 ("S", "84693766", False)])  # S order now works too
def test_barcode_check_uses_the_inspected_sizes_ean(size, shown, fails):
    po = SimpleNamespace(po_number="5100192172", article_number="1122111417002", style_number="8040",
                         barcode_number="84693767", taffeta_number="84693767", size_codes=CODES)
    insp = SimpleNamespace(po=po, size=size, color_name="ALMOND BROWN", po_id=1)
    out = run_check(None, insp, BY_NO[6], _jpeg(_code128(shown)), CheckInputs())
    assert CODES[size]["barcode_number"] in out.expected
    assert (out.status == "fail") is fails, (out.status, out.reason)
