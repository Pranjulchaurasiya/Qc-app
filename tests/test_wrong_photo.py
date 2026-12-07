"""A photo that does not show the item (phone test 2026-12-07: a person at a desk at check 1) is shown again, and
a clearly different kind of garment fails - it used to get only "color difference not confirmed"."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg

from app.services import jobs, verification
from app.services.ai_vision import AIResult


def _run(client, monkeypatch, result, no, ref=True):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification, "get_provider", lambda: SimpleNamespace(analyze=lambda task: result))
    vendor, po = own_vendor_and_po(client)
    if ref:   # an approved sample to compare with (PPS for colour, sealer for trims / print ...)
        admin = login(client, "admin", "admin123")
        for kind in ("pps", "sealer"):
            r = client.post(f"/api/pos/{po['id']}/references", headers=admin, data={"kind": kind, "color_name": po["color_name"]},
                            files={"file": ("r.jpg", textured_jpeg(rgb=(200, 200, 200), seed=3), "image/jpeg")})
            assert r.status_code == 201, r.text
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": po["sizes"][0]}).json()["id"]
    r = client.post(f"/api/inspections/{iid}/checks/{no}/evidence", headers=vendor,
                    files={"frame": ("f.jpg", textured_jpeg(rgb=(40, 40, 40), seed=9), "image/jpeg")})
    assert r.status_code == 200, r.text
    return r.json()


def test_colour_photo_without_the_garment_is_shown_again(client, monkeypatch):
    c = _run(client, monkeypatch, AIResult("unsure", 0.4, "", "Only a person at a desk is visible.", []), 1)
    assert c["status"] == "manual_review" and c["reason"].startswith("Reshow item: the garment is not clearly visible")


def test_colour_check_on_a_different_garment_fails(client, monkeypatch):
    c = _run(client, monkeypatch, AIResult("fail", 0.95, "white top", "A top instead of trousers.", ["different garment"]), 1)
    assert c["ai_suggestion"] == "fail" and "Different garment from the approved sample" in c["reason"]


def test_visual_check_without_the_item_is_shown_again(client, monkeypatch):
    c = _run(client, monkeypatch, AIResult("unsure", 0.3, "", "No trims visible in the frame.", []), 7)
    assert c["status"] == "manual_review" and c["reason"] == "Reshow item: No trims visible in the frame."
