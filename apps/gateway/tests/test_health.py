from fastapi.testclient import TestClient

from chargeresolve_gateway.main import app


def test_healthz() -> None:
    response = TestClient(app).get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": "dev"}  # an image's: its commit
