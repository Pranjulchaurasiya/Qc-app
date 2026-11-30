"""Query counts must not grow with the number of inspections (LEFT_WORK #19): the inspection list, detail and
dashboard load everything in a fixed number of queries. Uses its own vendor / PO."""
import uuid
from contextlib import contextmanager

from conftest import login, textured_jpeg
from sqlalchemy import event

from app.core.database import engine


@contextmanager
def count_queries():
    counter = {"n": 0}
    def on_execute(conn, cursor, statement, *_):
        # PRAGMA = SQLite set-up when the pool opens a new connection (random timing): not a query of the endpoint
        if not statement.lstrip().upper().startswith("PRAGMA"):
            counter["n"] += 1
    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        yield counter
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)


def _queries(client, path, headers):
    with count_queries() as c:
        assert client.get(path, headers=headers).status_code == 200
    return c["n"]


def test_query_counts_do_not_grow_with_inspections(client):
    admin, qc = login(client, "admin", "admin123"), login(client, "qc", "qc123")
    code = f"V-{uuid.uuid4().hex[:6]}"
    po = client.post("/api/pos", headers=admin, json={
        "po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": code, "article_number": "A", "style_number": "S",
        "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["S", "M", "L"],
        "weight_target_g": 200, "weight_tolerance_g": 10}).json()
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    vendor = login(client, name, "secret-pass-1")

    def add_inspection(size):
        iid = client.post("/api/inspections", headers=vendor, json={"po_id": po["id"], "color_name": "NAVY",
                                                                      "size": size}).json()["id"]
        for no in (1, 8, 12):   # a few captures each, so checks have evidence to load
            client.post(f"/api/inspections/{iid}/checks/{no}/evidence", headers=vendor,
                        files={"frame": ("f.jpg", textured_jpeg(), "image/jpeg")}, data={"measured": '{"weight_g": 205}'})
        return iid

    first = add_inspection("S")
    list_1 = _queries(client, "/api/inspections", vendor)
    detail_1 = _queries(client, f"/api/inspections/{first}", vendor)
    dash_1 = _queries(client, "/api/dashboard/summary", qc)

    add_inspection("M")
    last = add_inspection("L")
    assert _queries(client, "/api/inspections", vendor) == list_1          # 1 vs 3 inspections: same number
    assert _queries(client, f"/api/inspections/{last}", vendor) == detail_1
    assert _queries(client, "/api/dashboard/summary", qc) == dash_1
    assert list_1 <= 12 and detail_1 <= 12                                  # was ~40 per inspection / 45 per detail
