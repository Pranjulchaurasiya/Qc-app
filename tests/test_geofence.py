"""Geofence (user request 2026-12-07): the vendor's phone shares its location; every photo is stored with it and
compared with the vendor's factory point, which QC confirms from an inspection or an admin sets."""
from sqlalchemy.orm import sessionmaker

from conftest import login, own_vendor_and_po, textured_jpeg

from app.core.config import settings
from app.core.database import engine
from app.models import Inspection
from app.services import geofence, integrity, jobs, verification
from app.services.ai_vision import AIResult

Session = sessionmaker(bind=engine, expire_on_commit=False)
FACTORY = (28.6139, 77.2090)          # any fixed point
NEAR = (28.6145, 77.2095)             # ~80 m away
FAR = (28.7041, 77.1025)              # ~13.6 km away


def _start(client, monkeypatch):
    monkeypatch.setattr(settings, "geofence_enabled", True)
    monkeypatch.setattr(jobs, "kick", lambda *a, **k: None)
    monkeypatch.setattr(verification.barcode, "decode", lambda frame: [])
    monkeypatch.setattr(verification, "get_provider",
                        lambda: type("P", (), {"analyze": staticmethod(lambda t: AIResult("pass", 0.9, "ok", "ok", []))})())
    vendor, po = own_vendor_and_po(client)
    insp = client.post("/api/inspections", headers=vendor,
                       json={"po_id": po["id"], "color_name": po["color_name"], "size": po["sizes"][0]}).json()
    iid = insp["id"]

    def share(lat=None, lng=None, accuracy=15, reason=""):
        body = {"lat": lat, "lng": lng, "accuracy": accuracy} if lat is not None else {"reason": reason}
        r = client.post(f"/api/inspections/{iid}/location", headers=vendor, json=body)
        assert r.status_code == 204, r.text

    seed = iter(range(9000, 9100))

    def capture(no):
        r = client.post(f"/api/inspections/{iid}/checks/{no}/evidence", headers=vendor,
                        files={"frame": ("f.jpg", textured_jpeg(seed=next(seed)), "image/jpeg")})
        assert r.status_code == 200, r.text

    def qc_view():
        return client.get(f"/api/inspections/{iid}", headers=login(client, "qc", "qc123")).json()

    def check(no):
        return next(c for c in qc_view()["checks"] if c["check_no"] == no)
    return vendor, po, iid, share, capture, qc_view, check


def test_distance():
    assert 70 < geofence.distance_m(*FACTORY, *NEAR) < 90
    assert 13_000 < geofence.distance_m(*FACTORY, *FAR) < 14_500


def test_first_inspection_has_no_factory_point_and_qc_confirms_it(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    share(*FACTORY)
    capture(1)
    assert qc_view()["location"]["state"] == "no_site"
    g = check(1)["integrity"]["geo"]
    assert g["state"] == "no_site" and check(1)["integrity"]["level"] == "ok"    # shown, but not a flag
    with Session() as db:
        assert "location of check 1" in integrity.blocks_autopilot(db.get(Inspection, iid))   # not confirmed yet

    qc = login(client, "qc", "qc123")
    r = client.post(f"/api/inspections/{iid}/factory-location", headers=qc, json={})
    assert r.status_code == 200, r.text
    assert r.json()["location"]["state"] == "at_factory"
    capture(2)
    assert check(2)["integrity"]["geo"]["state"] == "at_factory"


def test_photo_taken_far_from_the_factory_is_an_alert(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    admin = login(client, "admin", "admin123")
    share(*FAR)
    r = client.post(f"/api/inspections/{iid}/factory-location", headers=admin,
                    json={"lat": FACTORY[0], "lng": FACTORY[1], "radius_m": 300})
    assert r.status_code == 200, r.text
    capture(4)
    i = check(4)["integrity"]
    assert i["level"] == "alert" and i["geo"]["state"] == "away" and "km from the factory" in i["messages"][-1]
    assert check(4)["status"] != "fail"                       # a flag for QC, never a verdict by itself
    share(*NEAR)
    capture(5)
    assert check(5)["integrity"]["geo"]["state"] == "at_factory" and qc_view()["location"]["distance_m"] < 100


def test_location_refused_is_a_warning(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    share(reason="permission denied")
    capture(1)
    i = check(1)["integrity"]
    assert i["level"] == "warn" and "permission denied" in i["geo"]["message"]


def test_old_location_counts_as_not_shared(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    share(*FACTORY)
    monkeypatch.setattr(settings, "geofence_stale_seconds", -1)
    capture(1)
    assert check(1)["integrity"]["geo"]["state"] == "stale"


def test_who_may_send_what(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    qc = login(client, "qc", "qc123")
    assert client.post(f"/api/inspections/{iid}/location", headers=qc, json={"lat": 1, "lng": 1}).status_code == 403
    assert client.post(f"/api/inspections/{iid}/factory-location", headers=vendor, json={}).status_code == 403
    # QC confirms the vendor's location; only an admin may type coordinates
    assert client.post(f"/api/inspections/{iid}/factory-location", headers=qc,
                       json={"lat": 1, "lng": 1}).status_code == 403
    assert client.post(f"/api/inspections/{iid}/factory-location", headers=qc, json={}).status_code == 409   # none shared
    assert client.post(f"/api/inspections/{iid}/location", headers=vendor, json={"lat": 91, "lng": 1}).status_code == 422
    assert client.post(f"/api/inspections/{iid}/location", headers=vendor, json={"lat": 10}).status_code == 422


def test_geofence_off_stores_nothing(client, monkeypatch):
    vendor, po, iid, share, capture, qc_view, check = _start(client, monkeypatch)
    monkeypatch.setattr(settings, "geofence_enabled", False)
    share(*FAR)
    capture(14)
    assert check(14)["integrity"] is None and qc_view()["location"] is None
