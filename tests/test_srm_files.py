"""SRM PO files (option A, 2026-12-03): the PO TXT fills every size's expected tag values, the Barcode / TF PDFs and
the PP photo become references QC sees next to each check, and check 2 matches the whole tag field by field.
Test data is made up in the same format as the real SRM files - no company files in the repo."""
import uuid
from types import SimpleNamespace

from conftest import login, textured_jpeg
from fpdf import FPDF

from app.checklist import BY_NO
from app.models import CheckStatus
from app.services import srm_files, verification
from app.services.ai_vision import AIResult
from app.services.verification import CheckInputs, run_check

SIZES = [("S", "001", "11110001", "34 INCH", 31), ("M", "002", "11110002", "36 INCH", 58), ("L", "003", "11110003", "38 INCH", 60)]


def po_txt(po: str, color="WHITE", mrp=" 325.00 ") -> bytes:
    rows = []
    for n, (size, art, ean, inch, qty) in enumerate(reversed(SIZES), 1):   # SRM order is not small-to-large
        rows.append("\t".join([po, f"{n * 10:05d}", f"00000999000{art}".ljust(40), "121090201", ean.ljust(18),
                               color.ljust(20), inch, size.ljust(18), "S26", "V2LD99999", "LADIES KNITS CROP TOPHS",
                               "", mrp, "SLD", f"{qty} N", "", ""]))
    return ("\r\n".join(rows) + "\r\n").encode()


def tag_pdf(lines_per_page: list[list[str]]) -> bytes:
    pdf = FPDF(unit="pt", format=(128, 269))
    pdf.set_font("helvetica", size=8)
    for lines in lines_per_page:
        pdf.add_page()
        for ln in lines:
            pdf.cell(0, 12, ln, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def _load(client, headers, vendor_code="V-srm", **files):
    return client.post("/api/pos/srm-files", headers=headers, data={"vendor_code": vendor_code},
                       files={k: v for k, v in files.items()})


def test_parse_po_txt_orders_sizes_and_reads_every_field():
    lines = srm_files.parse_po_txt(po_txt("5100000001").decode())
    f = srm_files.po_fields(lines)
    assert f["sizes"] == ["S", "M", "L"] and f["order_qty"] == 149 and f["color_name"] == "WHITE"
    assert f["mc"] == "LADIES KNITS CROP TOPHS"          # MC = merchandise category = PRODUCT on the tag
    assert f["size_codes"]["M"] == {"article_number": "999000002", "barcode_number": "11110002",
                                    "taffeta_number": "11110002", "inch_size": "36 INCH", "mrp": "325", "season": "S26",
                                    "design_no": "V2LD99999", "style": "SLD", "product": "LADIES KNITS CROP TOPHS",
                                    "order_qty": "58", "mc_code": "121090201"}


def test_load_po_tag_pdfs_and_pp_photo(client):
    admin = login(client, "admin", "admin123")
    po = f"51{uuid.uuid4().int % 10**8:08d}"
    pages = [[size, f"{inch} 1 N S26", "COLOR WHITE", f"ARTICLE NO. 999000{art}", ean] for size, art, ean, inch, _ in SIZES]
    pages.append(["SOME OTHER TAG", "ARTICLE NO. 123456789"])                       # not on this PO
    code = f"V-{uuid.uuid4().hex[:6]}"
    vname = f"vendor-{uuid.uuid4().hex[:6]}"
    assert client.post("/api/users", headers=admin, json={"username": vname, "password": "secret-pass-1",
                                                          "role": "vendor", "vendor_code": code}).status_code == 201
    r = _load(client, admin, code, po_txt=("PO.TXT", po_txt(po), "text/plain"),
              barcode_pdf=("Barcode.PDF", tag_pdf(pages), "application/pdf"),
              tf_pdf=("TF.PDF", tag_pdf([[f"999000{a}", f"{s} WHITE", e] for s, a, e, _, _ in SIZES]), "application/pdf"),
              pp_photo=("pp.jpg", textured_jpeg(), "image/jpeg"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] and body["po"]["sizes"] == ["S", "M", "L"]
    tags = {x["size"]: x for x in body["references"] if x["kind"] == "barcode_tag"}
    assert set(tags) == {"S", "M", "L"} and body["skipped_pages"] == ["barcode_tag page 4"]
    assert sum(x["kind"] == "taffeta" for x in body["references"]) == 3
    assert any(x["kind"] == "pps" for x in body["references"])

    # the vendor starts size M: QC sees M's tag values and only M's tag / TF artwork (+ PP photo)
    vendor = login(client, vname, "secret-pass-1")
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": body["po"]["id"], "color_name": "WHITE", "size": "M"}).json()["id"]
    qc = login(client, "qc", "qc123")
    refs = client.get(f"/api/inspections/{iid}/references", headers=qc).json()
    assert refs["tag"]["ean"] == "11110002" and refs["tag"]["inch_size"] == "36 INCH" and refs["tag"]["mrp"] == "325"
    assert {(x["kind"], x["size"]) for x in refs["checks"]["6"]} == {("barcode_tag", "M"), ("taffeta", "M")}
    assert [x["kind"] for x in refs["checks"]["11"]] == ["pps"] and [x["kind"] for x in refs["checks"]["1"]] == ["pps"]
    img = client.get(refs["checks"]["2"][0]["url"], headers=qc)
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"

    # loading the barcode PDF again replaces the earlier pages, it does not add a second set
    again = client.post("/api/pos/srm-files", headers=qc, data={"po_number": po},
                        files={"barcode_pdf": ("Barcode.PDF", tag_pdf(pages[:3]), "application/pdf")})
    assert again.status_code == 200, again.text
    refs = client.get(f"/api/inspections/{iid}/references", headers=qc).json()
    assert len(refs["checks"]["2"]) == 1


def test_only_admin_loads_po_data_and_new_po_needs_vendor(client):
    qc = login(client, "qc", "qc123")
    assert client.post("/api/pos/srm-files", headers=qc,
                       files={"po_txt": ("PO.TXT", po_txt("5199999991"), "text/plain")}).status_code == 403
    admin = login(client, "admin", "admin123")
    r = client.post("/api/pos/srm-files", headers=admin, files={"po_txt": ("PO.TXT", po_txt("5199999992"), "text/plain")})
    assert r.status_code == 422 and "vendor" in r.json()["detail"]
    r = _load(client, admin, po_txt=("PO.TXT", b"not a po file", "text/plain"))
    assert r.status_code == 422


def _tag_check(monkeypatch, observed: str, size="M"):
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda task: AIResult("pass", 0.95, observed, "read", [])))
    f = srm_files.po_fields(srm_files.parse_po_txt(po_txt("5100000002").decode()))
    po = SimpleNamespace(**f, suppliers=[], shipments=[])
    insp = SimpleNamespace(po=po, size=size, color_name="WHITE")
    return run_check(None, insp, BY_NO[2], textured_jpeg(), CheckInputs())


def test_tag_check_matches_every_field(monkeypatch):
    out = _tag_check(monkeypatch, "SIZE: M | INCH: 36 INCH | COLOR: WHITE | EAN: 11110002 | ARTICLE: 999000002 | "
                                  "DESIGN: V2LD99999 | STYLE: SLD | SEASON: S26 | MRP: ₹ 325.00 | PRODUCT: LADIES KNITS")
    assert out.suggestion == CheckStatus.PASS and "All 9 tag fields" in out.reason


def test_tag_check_names_the_wrong_field(monkeypatch):
    out = _tag_check(monkeypatch, "SIZE: M | INCH: 36 INCH | COLOR: WHITE | EAN: 11110002 | SEASON: S25 | MRP: 299")
    assert out.suggestion == CheckStatus.FAIL
    assert "MRP on tag '299', PO says '325'" in out.reason and "Season on tag 'S25', PO says 'S26'" in out.reason


def test_tag_check_without_color_goes_to_qc(monkeypatch):
    out = _tag_check(monkeypatch, "SIZE: M | MRP: 325")
    assert out.status == CheckStatus.MANUAL_REVIEW and out.suggestion is None


def test_mc_check_reads_the_product_line(monkeypatch):
    """QC team 2026-12-03: MC is the PRODUCT on the barcode label, not the master carton."""
    seen = {}

    def run(text):
        def analyze(task):
            seen["task"] = task.instruction
            return AIResult("pass", 0.95, text, "read", [])
        monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(analyze=analyze))
        f = srm_files.po_fields(srm_files.parse_po_txt(po_txt("5100000003").decode()))
        insp = SimpleNamespace(po=SimpleNamespace(**f, suppliers=[], shipments=[]), size="M", color_name="WHITE")
        return run_check(None, insp, BY_NO[3], textured_jpeg(), CheckInputs())

    ok = run("LADIES KNITS CROP TOPHS")
    assert ok.suggestion == CheckStatus.PASS and "PRODUCT" in seen["task"]
    bad = run("LADIES CIGARETTE PANT")
    assert bad.suggestion == CheckStatus.FAIL and "LADIES KNITS CROP TOPHS" in bad.reason


def test_mc_check_accepts_the_srm_short_mc_name(monkeypatch):
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda task: AIResult("pass", 0.9, "MC - L-CIG-PANT", "read", [])))
    f = srm_files.po_fields(srm_files.parse_po_txt(po_txt("5100000004").decode()))
    f["size_codes"]["M"]["mc_name"] = "L_CIG_PANT"
    f["mc"] = "LADIES CIGARETTE PANT"
    insp = SimpleNamespace(po=SimpleNamespace(**f, suppliers=[], shipments=[]), size="M", color_name="WHITE")
    out = run_check(None, insp, BY_NO[3], textured_jpeg(), CheckInputs())
    assert out.suggestion == CheckStatus.PASS and "L_CIG_PANT" in out.expected
