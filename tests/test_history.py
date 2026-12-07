"""QC's saved history (user request 2026-12-07): built from the database, for QC only, newest first, with captures,
the AI result, QC's decisions and resets."""
from types import SimpleNamespace

from conftest import login, own_vendor_and_po, textured_jpeg

from app.core.config import settings
from app.services import jobs, verification
from app.services.ai_vision import AIResult


def test_history_lists_captures_decisions_and_resets(client, monkeypatch):
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification, "get_provider",
                        lambda: SimpleNamespace(analyze=lambda task: AIResult("fail", 0.95, "creases", "Creases.", ["crease"])))
    vendor, po = own_vendor_and_po(client)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": po["sizes"][0]}).json()["id"]
    qc = login(client, "qc", "qc123")
    send = lambda: client.post(f"/api/inspections/{iid}/checks/16/evidence", headers=vendor,
                               files={"frame": ("f.jpg", textured_jpeg(seed=77), "image/jpeg")})
    assert send().status_code == 200
    assert client.post(f"/api/inspections/{iid}/checks/16/reset", headers=qc, json={"reason": "blurry"}).status_code == 200
    assert send().status_code == 200
    assert client.post(f"/api/inspections/{iid}/checks/16/review", headers=qc,
                       json={"status": "fail", "comment": "creases on front"}).status_code == 200

    r = client.get(f"/api/inspections/{iid}/history", headers=qc)
    assert r.status_code == 200, r.text
    events = r.json()
    kinds = [e["kind"] for e in events]
    assert kinds.count("capture") == 2 and "reset" in kinds and "review" in kinds and kinds[-1] == "start"
    assert [e["at"] for e in events] == sorted((e["at"] for e in events), reverse=True)    # newest first
    capture = next(e for e in events if e["kind"] == "capture")
    assert capture["check_no"] == 16 and "AI: Fail – QC to confirm" in capture["text"] and capture["level"] == "fail"
    reset = next(e for e in events if e["kind"] == "reset")
    assert "asked for the photo again" in reset["text"] and reset["detail"] == "blurry"
    review = next(e for e in events if e["kind"] == "review")
    assert "marked it Fail" in review["text"] and review["detail"] == "creases on front"


def test_vendor_cannot_read_the_history(client):
    vendor, po = own_vendor_and_po(client)
    iid = client.post("/api/inspections", headers=vendor,
                      json={"po_id": po["id"], "color_name": po["color_name"], "size": po["sizes"][0]}).json()["id"]
    assert client.get(f"/api/inspections/{iid}/history", headers=vendor).status_code == 403


def test_ai_wait_is_short():
    assert settings.ai_timeout_s * (settings.ai_max_retries + 1) <= 60    # one photo never waits minutes for the AI
