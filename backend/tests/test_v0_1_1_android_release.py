from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app


def test_cors_origins_setting_parses_capacitor_origins(monkeypatch):
    monkeypatch.setenv(
        "NEXUS_MEDIA_CORS_ORIGINS",
        "https://localhost,http://localhost,capacitor://localhost",
    )
    s = Settings()
    assert "https://localhost" in s.cors_origins
    assert "capacitor://localhost" in s.cors_origins


def test_health_endpoint_reports_v0_1_1_beta():
    with TestClient(app) as client:
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["version"] == "0.1.1-beta"
