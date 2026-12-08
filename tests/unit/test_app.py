from fastapi.testclient import TestClient

from app.main import create_app


def test_health_and_auth_required():
    client = TestClient(create_app())
    response = client.get("/api/v1/health")
    assert response.status_code == 200 and response.json()["status"]
    assert client.get("/api/v1/identity/me").status_code == 401
    assert client.get("/api/v1/admin/platform/outbox").status_code == 401
