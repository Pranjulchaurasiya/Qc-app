"""Fetch from SRM (option B, SRM PR #527): only the PO number is given; the PO TXT, barcode tag PDF and taffeta PDF
come from the SRM label API and the article photo from the article master. SRM is faked here - never called."""
import base64
import json
import uuid

import httpx
import pytest
from conftest import login, textured_jpeg
from test_srm_files import SIZES, po_txt, tag_pdf

from app.services import jobs, srm_api

KEY = "test-label-key"
URL = "https://srm.example/functions/v1/download-po-barcode"


def _pages():
    return [[size, f"{inch} 1 N S26", "COLOR WHITE", f"ARTICLE NO. 999000{art}", ean] for size, art, ean, inch, _ in SIZES]


@pytest.fixture
def srm(monkeypatch):
    """A fake SRM: records each request; `answers` lets a test change what a format returns."""
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(srm_api.settings, "srm_label_api_url", URL)
    monkeypatch.setattr(srm_api.settings, "srm_label_api_key", KEY)
    state = {"calls": [], "answers": {}, "photo": True}

    def handler(req: httpx.Request) -> httpx.Response:
        state["calls"].append(req)
        if req.url.host == "files.v2retail.net":
            return httpx.Response(200, content=tag_pdf(_pages()), headers={"content-type": "application/pdf"})
        if req.url.host == "articlemaster.v2retail.net":
            if state["photo"] and req.url.path == "/0999000001.jpg":
                return httpx.Response(200, content=textured_jpeg(), headers={"content-type": "image/jpeg"})
            return httpx.Response(404, text="not found", headers={"content-type": "text/html"})
        assert str(req.url) == URL and req.headers["X-Label-Api-Key"] == KEY
        body = json.loads(req.content)
        po, fmt = body["po_numbers"][0], body["format"]
        if fmt in state["answers"]:
            return state["answers"][fmt]
        if fmt == "potxt":
            return httpx.Response(200, json={"ok": True, "format": "potxt", "results": [
                {"po_number": po, "ok": True, "line_count": 3, "txt_base64": base64.b64encode(po_txt(po)).decode()}]})
        return httpx.Response(200, json={"ok": True, "status": "done", "url": f"https://files.v2retail.net/label-api/{po}-{fmt}.pdf",
                                         "cached": True, "label_count": 3})

    monkeypatch.setattr(srm_api, "client", lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    return state


def _new_po():
    return f"51{uuid.uuid4().int % 10**8:08d}"


def test_fetch_creates_the_po_with_tags_taffeta_and_article_photo(client, srm):
    admin, po = login(client, "admin", "admin123"), _new_po()
    r = client.post("/api/pos/srm-fetch", headers=admin, json={"po_number": po, "vendor_code": "V-srm-api"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["created"] and out["po"]["sizes"] == ["S", "M", "L"] and out["notes"] == []
    kinds = sorted((x["kind"], x["size"]) for x in out["references"])
    assert kinds == sorted([("barcode_tag", s) for s, *_ in SIZES] + [("taffeta", s) for s, *_ in SIZES] + [("pps", None)])
    assert {json.loads(c.content)["format"] for c in srm["calls"] if c.url.host == "srm.example"} == {"potxt", "pricetag", "tft"}


def test_without_label_pdfs_or_photo_the_po_still_loads_and_says_what_is_missing(client, srm):
    srm["answers"]["tft"] = httpx.Response(422, json={"ok": False, "status": "failed", "error": "no live lines"})
    srm["photo"] = False
    admin, po = login(client, "admin", "admin123"), _new_po()
    out = client.post("/api/pos/srm-fetch", headers=admin, json={"po_number": po, "vendor_code": "V-srm-api"}).json()
    assert {x["kind"] for x in out["references"]} == {"barcode_tag"}
    assert any(n.startswith("taffeta PDF: SRM: no live lines") for n in out["notes"])
    assert any("upload the PP sample photo" in n for n in out["notes"])


@pytest.mark.parametrize("status,code,text", [(401, 502, "wrong or missing"), (429, 502, "30 requests a minute"),
                                              (503, 503, "not switched on")])
def test_srm_errors_are_explained(client, srm, status, code, text):
    srm["answers"]["potxt"] = httpx.Response(status, json={"ok": False})
    r = client.post("/api/pos/srm-fetch", headers=login(client, "admin", "admin123"),
                    json={"po_number": _new_po(), "vendor_code": "V-srm-api"})
    assert r.status_code == code and text in r.json()["detail"]


def test_a_pdf_link_outside_files_v2retail_is_not_downloaded(client, srm):
    srm["answers"]["pricetag"] = httpx.Response(200, json={"ok": True, "url": "https://evil.example/x.pdf"})
    out = client.post("/api/pos/srm-fetch", headers=login(client, "admin", "admin123"),
                      json={"po_number": _new_po(), "vendor_code": "V-srm-api"}).json()
    assert any("outside files.v2retail.net" in n for n in out["notes"])
    assert not any(c.url.host == "evil.example" for c in srm["calls"])


def test_not_set_up_and_not_admin(client, srm, monkeypatch):
    assert client.post("/api/pos/srm-fetch", headers=login(client, "qc", "qc123"),
                       json={"po_number": _new_po()}).status_code == 403
    monkeypatch.setattr(srm_api.settings, "srm_label_api_key", "")
    r = client.post("/api/pos/srm-fetch", headers=login(client, "admin", "admin123"), json={"po_number": _new_po()})
    assert r.status_code == 503 and "SRM_LABEL_API_KEY" in r.json()["detail"] and srm["calls"] == []
    assert client.post("/api/pos/srm-fetch", headers=login(client, "admin", "admin123"),
                       json={"po_number": "12345"}).status_code == 422
