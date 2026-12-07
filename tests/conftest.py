import io
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="qc-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
if os.environ.get("TEST_DATABASE_URL"):
    # Run the whole suite on PostgreSQL / Supabase, e.g.
    #   TEST_DATABASE_URL=postgresql+psycopg://user:pw@host:5432/qc_test pytest
    # Tables go in their own schema (as in production), wiped at the start - never point this at real data.
    from sqlalchemy import create_engine, text

    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
    os.environ["DB_SCHEMA"] = _schema = os.environ.get("TEST_DB_SCHEMA", "qc_test")
    _e = create_engine(os.environ["DATABASE_URL"])
    with _e.begin() as _c:
        _c.execute(text(f'DROP SCHEMA IF EXISTS "{_schema}" CASCADE'))
        _c.execute(text(f'CREATE SCHEMA "{_schema}"'))
    _e.dispose()
os.environ["STORAGE_DIR"] = f"{_tmp}/storage"
os.environ["AI_PROVIDER"] = "mock"
os.environ["GEMINI_API_KEY"] = ""          # never call the real AI from tests, even with a key in .env
os.environ["ANTHROPIC_API_KEY"] = ""
# Never reach real outside services from tests (found 2026-12-02: with the LiveKit keys from .env the test app ran
# the agent runner, which started a REAL agent for test inspection 1 in LiveKit room "qc-1" - the same room name as
# a real inspection - and its DB polling made test_performance's query counts flaky). Tests that need LiveKit set
# fake keys themselves.
os.environ["AGENT_RUNNER"] = "off"
os.environ["GEOFENCE_ENABLED"] = "false"   # on in tests/test_geofence.py only, so other tests need no location
os.environ["LIVEKIT_URL"] = ""
os.environ["LIVEKIT_API_KEY"] = ""
os.environ["LIVEKIT_API_SECRET"] = ""
os.environ["ALERT_WEBHOOK_URL"] = ""
os.environ["JOB_RUNNER"] = "off"   # no job polling during tests (tests call run_due)
os.environ["AUTH_ENABLED"] = "true"   # tests cover login + permissions; test_no_auth switches it off
os.environ["JWT_SECRET"] = "test-secret-that-is-at-least-32-bytes-long"
os.environ["SEED_DEMO_DATA"] = "true"
os.environ["AGENT_CAPTURE_DELAY_S"] = "0.2"  # short countdown after a tap (default 3 s); tests of it set their own
os.environ["AGENT_IDLE_AFTER_DONE_S"] = "0"   # agents in tests leave right after "done" (tests of #22 set it)

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


# Same values as the demo PO-1001 (app/seed.py), so a test can have its own copy instead of sharing PO-1001.
DEMO_PO = dict(asn_number="ASN-5001", article_number="ART-7788", style_number="ST-7788", color_name="NAVY BLUE",
               mc="20 PCS / CTN", barcode_number="8901234567890", taffeta_number="TF-7788-M", sizes=["S", "M", "L"],
               weight_target_g=210, weight_tolerance_g=10, gsm_target=180, gsm_tolerance=8,
               size_chart={"M": {"chest_cm": [52, 1.0], "length_cm": [70, 1.5]}},
               packing_norms={"pcs_per_inner": 5, "inners_per_carton": 4}, order_qty=1200)


def own_vendor_and_po(client, **po_fields) -> tuple[dict, dict]:
    """A new vendor (own vendor code) with one PO like PO-1001. Tests that use this share nothing, so they pass
    in any order (LEFT_WORK #23). Returns (vendor login headers, PO)."""
    import uuid
    admin = login(client, "admin", "admin123")
    code, name = f"V-{uuid.uuid4().hex[:6]}", f"vendor-{uuid.uuid4().hex[:6]}"
    assert client.post("/api/users", headers=admin, json={"username": name, "password": "secret-pass-1",
                                                          "role": "vendor", "vendor_code": code}).status_code == 201
    r = client.post("/api/pos", headers=admin, json={"po_number": f"PO-{uuid.uuid4().hex[:8]}", "vendor_code": code,
                                                     **(DEMO_PO | po_fields)})
    assert r.status_code == 201, r.text
    return login(client, name, "secret-pass-1"), r.json()


def login(client, user, pw):
    r = client.post("/api/auth/login", data={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def textured_jpeg(rgb=(30, 40, 90), seed=0) -> bytes:
    """A sharp, fabric-like image (noise around a base color) so the quality gate passes."""
    rng = np.random.default_rng(seed)
    arr = np.clip(np.array(rgb) + rng.normal(0, 25, (400, 400, 3)), 0, 255).astype("uint8")
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def flat_jpeg(rgb=(30, 40, 90)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (400, 400), rgb).save(buf, format="JPEG")
    return buf.getvalue()
