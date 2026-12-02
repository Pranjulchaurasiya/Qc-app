"""LEFT_WORK #21: blurry / dark photos for checks 6 and 17-20 get "Reshow item" (the live agent asks again)
instead of a misleading result. A barcode decoded from the photo is never blocked: decoding is exact."""
import io
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import textured_jpeg
from PIL import Image

from app.checklist import BY_NO
from app.services import verification
from app.services.verification import CheckInputs, run_check


def _blurry_jpeg() -> bytes:
    arr = np.full((400, 400, 3), 128, dtype="uint8")   # no detail at all: Laplacian variance ~0
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG")
    return buf.getvalue()


def _insp():
    po = SimpleNamespace(po_number="P1", article_number="A1", style_number="S1", barcode_number="84693767",
                         taffeta_number="84693767", size_codes={}, suppliers=[], shipments=[], asn_number=None)
    return SimpleNamespace(po=po, size="M", color_name="NAVY", po_id=1)


@pytest.fixture(autouse=True)
def no_ai(monkeypatch):
    seen = []
    from app.services.ai_vision import AIResult
    fake = SimpleNamespace(analyze=lambda task: seen.append(task) or AIResult("unsure", 0.0, "", "", []))
    monkeypatch.setattr(verification, "get_provider", lambda: fake)
    return seen


def test_blurry_barcode_photo_asks_to_reshow(monkeypatch):
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    out = run_check(None, _insp(), BY_NO[6], _blurry_jpeg(), CheckInputs())
    assert out.status == "manual_review" and out.reason.startswith("Reshow item") and "blurry" in out.reason


def test_sharp_photo_without_barcode_keeps_the_old_message(monkeypatch):
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    out = run_check(None, _insp(), BY_NO[6], textured_jpeg(), CheckInputs())
    assert out.reason == "Unable to read - show labels closer."


def test_barcode_read_from_a_soft_photo_is_not_blocked(monkeypatch):
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: ["84693767"])
    out = run_check(None, _insp(), BY_NO[6], _blurry_jpeg(), CheckInputs())
    assert not out.reason.startswith("Reshow") and "84693767" in out.observed


@pytest.mark.parametrize("no", [17, 18, 19, 20])
def test_blurry_supplier_photo_asks_to_reshow_before_any_ai_call(no, no_ai):
    out = run_check(None, _insp(), BY_NO[no], _blurry_jpeg(), CheckInputs(supplier_code="PB-01"))
    assert out.status == "manual_review" and out.reason.startswith("Reshow item") and no_ai == []
