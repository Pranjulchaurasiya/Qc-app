from conftest import login, own_vendor_and_po, textured_jpeg


def test_qc_can_view_vendor_capture(client):
    vendor, po = own_vendor_and_po(client)   # own vendor + PO: no clash with other tests, any order
    qc = login(client, "qc", "qc123")
    iid = client.post("/api/inspections", headers=vendor, json={"po_id": po["id"], "color_name": "NAVY BLUE", "size": "M"}).json()["id"]
    img = textured_jpeg(seed=7)
    r = client.post(f"/api/inspections/{iid}/checks/2/evidence", headers=vendor, files={"frame": ("f.jpg", img, "image/jpeg")})
    assert r.status_code == 200, r.text

    chk = next(c for c in client.get(f"/api/inspections/{iid}", headers=qc).json()["checks"] if c["check_no"] == 2)
    assert len(chk["evidence_ids"]) == 1
    ev = chk["evidence_ids"][0]
    r = client.get(f"/api/inspections/{iid}/evidence/{ev}", headers=qc)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and len(r.content) > 0
    # evidence id must belong to the inspection in the URL
    assert client.get(f"/api/inspections/{iid + 999}/evidence/{ev}", headers=qc).status_code == 404
