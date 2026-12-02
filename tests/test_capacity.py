"""Load test 2026-12-02: a photo check held its database connection while the AI answered (5-40 s), so only
~15 checks ran at once and 50 vendors got pool timeouts. Checks must hand the connection back first."""
import uuid

import pytest
from conftest import login, textured_jpeg
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app.models import CheckResult, Inspection, NominatedVendor, PurchaseOrder, ReferenceAsset, User
from app.services import verification
from app.services.ai_vision import AIResult
from app.services.evidence import record_evidence
from app.services.verification import CheckInputs


@pytest.fixture
def setup(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'cap.db').as_posix()}")
    Base.metadata.create_all(engine)
    seen = []

    class AI:   # records how many connections are checked out while "the AI" is thinking
        def analyze(self, task):
            seen.append(engine.pool.checkedout())
            return AIResult("pass", 0.9, "NAVY M PB-01", "ok", [])

        def explain(self, failure):
            return None

    monkeypatch.setattr(verification, "get_provider", lambda: AI())
    monkeypatch.setattr(verification.storage, "read_file", lambda path: textured_jpeg(seed=3))
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        user = User(username=f"v{uuid.uuid4().hex[:6]}", password_hash="x", role="vendor", vendor_code="V1")
        po = PurchaseOrder(po_number="P1", vendor_code="V1", article_number="A", style_number="S", color_name="NAVY",
                           mc="M", barcode_number="1", taffeta_number="2", sizes=["M"])
        db.add_all([user, po, NominatedVendor(category="polybag", supplier_code="PB-01", supplier_name="PolyPack")])
        db.flush()
        db.add(ReferenceAsset(po_id=po.id, kind="main_label", file_path="ref.jpg"))
        insp = Inspection(po_id=po.id, vendor_user_id=user.id, color_name="NAVY", size="M",
                          checks=[CheckResult(check_no=n) for n in range(1, 21)])
        db.add(insp)
        db.commit()
    yield engine, seen
    engine.dispose()


@pytest.mark.parametrize("check_no", [2, 4, 20])   # plain AI read, reference lookup + AI, nominated vendor lookup + AI
def test_no_connection_is_held_while_the_ai_answers(setup, check_no):
    engine, seen = setup
    with sessionmaker(bind=engine, expire_on_commit=False)() as db:
        insp = db.get(Inspection, 1)                       # like the endpoint: load first, then run the check
        chk = record_evidence(db, insp, check_no, textured_jpeg(), CheckInputs())
        assert chk.evidence and chk.status                 # result still saved normally
    assert seen and all(n == 0 for n in seen), seen        # 0 connections checked out during every AI call


def test_inspection_list_paging(client):
    admin, qc = login(client, "admin", "admin123"), login(client, "qc", "qc123")
    code = f"V-{uuid.uuid4().hex[:6]}"
    name = f"vendor-{uuid.uuid4().hex[:6]}"
    client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1", "role": "vendor",
                                                   "vendor_code": code})
    vendor = login(client, name, "secret-pass-1")
    for _ in range(2):   # two inspections, so there is a second page
        po = client.post("/api/pos", headers=admin, json={
            "po_number": f"PO-{uuid.uuid4().hex[:6]}", "vendor_code": code, "article_number": "A", "style_number": "S",
            "color_name": "NAVY", "mc": "M", "barcode_number": "1", "taffeta_number": "2", "sizes": ["M"]}).json()
        assert client.post("/api/inspections", headers=vendor,
                           json={"po_id": po["id"], "color_name": "NAVY", "size": "M"}).status_code == 201
    everything = client.get("/api/inspections", headers=qc).json()
    page = client.get("/api/inspections?limit=1&offset=1", headers=qc).json()
    assert [i["id"] for i in page] == [everything[1]["id"]]       # newest first, same order as the full list
    assert len(client.get("/api/inspections?limit=1", headers=vendor).json()) == 1
    assert client.get("/api/inspections?limit=0", headers=qc).status_code == 422
