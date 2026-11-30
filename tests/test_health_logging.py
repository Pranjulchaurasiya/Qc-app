"""Readiness check, request ids, structured logs and the error answer (LEFT_WORK #16 / #18)."""
import json
import logging

from fastapi.testclient import TestClient

from app.core import health
from app.core.config import settings
from app.core.logging_setup import JsonFormatter, request_id
from app.main import app


def test_health_and_ready(client):
    assert client.get("/health").json()["status"] == "ok"
    r = client.get("/ready")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ready"
    assert body["checks"]["database"]["ok"] and body["checks"]["database"]["schema"] == body["checks"]["database"]["expected"]
    assert body["checks"]["storage"]["ok"]
    assert {"ai_provider", "livekit", "agent_runner", "autopilot", "login_required"} <= set(body["settings"])


def test_not_ready_when_database_or_storage_fails(client, monkeypatch, tmp_path):
    monkeypatch.setattr(health, "_database", lambda: {"ok": False, "error": "database schema is not at the latest migration"})
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["status"] == "not_ready"
    monkeypatch.undo()
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")                                  # storage path is a file: cannot be written to
    monkeypatch.setattr(settings, "storage_dir", str(blocker))
    r = client.get("/ready")
    assert r.status_code == 503 and not r.json()["checks"]["storage"]["ok"]


def test_request_log_line_carries_the_request_id(client, caplog):
    with caplog.at_level(logging.INFO, logger="qc.http"):
        logging.getLogger("qc").propagate = True          # let caplog see the app logger
        try:
            client.get("/api/checklist", headers={"X-Request-ID": "trace-77"})
        finally:
            logging.getLogger("qc").propagate = False
    line = next(r for r in caplog.records if r.name == "qc.http" and r.path == "/api/checklist")
    assert line.status == 200 and line.request_id == "trace-77"


def test_request_id_is_returned_and_reused(client):
    r = client.get("/api/checklist")
    assert len(r.headers["X-Request-ID"]) == 12
    assert client.get("/api/checklist", headers={"X-Request-ID": "abc-123"}).headers["X-Request-ID"] == "abc-123"


def test_json_log_line():
    token = request_id.set("req-9")
    try:
        record = logging.LogRecord("qc.http", logging.INFO, __file__, 1, "GET %s -> %s", ("/api/x", 200), None)
        record.status, record.duration_ms = 200, 3.2
        line = json.loads(JsonFormatter().format(record))
    finally:
        request_id.reset(token)
    assert line["msg"] == "GET /api/x -> 200" and line["request_id"] == "req-9" and line["status"] == 200
    assert line["level"] == "INFO" and line["logger"] == "qc.http"


def test_unhandled_error_returns_request_id_not_a_stack_trace():
    def boom():
        raise RuntimeError("secret internal detail")
    app.add_api_route("/api/_test_boom", boom)
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            r = c.get("/api/_test_boom")
        assert r.status_code == 500
        assert r.json() == {"detail": "Internal server error", "request_id": r.headers["X-Request-ID"]}
        assert "secret" not in r.text
    finally:
        app.router.routes = [rt for rt in app.router.routes if getattr(rt, "path", "") != "/api/_test_boom"]


def test_cors_allows_only_listed_origins(monkeypatch):
    """CORS_ORIGINS: "*" allows any site (testing); a list allows only those sites (production: SRM domains)."""
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware
    monkeypatch.setattr(settings, "cors_origins", "https://srm.example.com/, https://srm-staging.example.com")
    assert settings.cors_origin_list == ["https://srm.example.com", "https://srm-staging.example.com"]
    probe = FastAPI()
    probe.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_methods=["*"], allow_headers=["*"])
    probe.add_api_route("/x", lambda: {"ok": True})
    with TestClient(probe) as c:
        ok = c.options("/x", headers={"Origin": "https://srm.example.com", "Access-Control-Request-Method": "GET"})
        bad = c.options("/x", headers={"Origin": "https://evil.example.net", "Access-Control-Request-Method": "GET"})
    assert ok.headers.get("access-control-allow-origin") == "https://srm.example.com"
    assert "access-control-allow-origin" not in bad.headers
    monkeypatch.setattr(settings, "cors_origins", "*")
    assert settings.cors_origin_list == ["*"]
