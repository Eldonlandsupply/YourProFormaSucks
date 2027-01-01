"""API coverage for authenticated exports, PDF generation, and input limits."""

from fastapi.testclient import TestClient

import app as application
import database


def _register_and_login(client: TestClient) -> dict[str, str]:
    credentials = {"username": "exporter", "password": "secure-password"}
    assert client.post("/register", json=credentials).status_code == 200
    token = client.post("/login", json=credentials).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_pdf_and_xlsx_exports_succeed_for_owner(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        headers = _register_and_login(client)
        generated = client.post(
            "/generate",
            headers=headers,
            json={"monthly_revenue": 10_000},
        )
        assert generated.status_code == 200
        model_id = generated.json()["model_id"]

        pdf = client.get(f"/export/pdf/{model_id}", headers=headers)
        assert pdf.status_code == 200
        assert pdf.headers["content-type"].startswith("application/pdf")
        assert pdf.content.startswith(b"%PDF")
        assert "filename=" in pdf.headers["content-disposition"]

        xlsx = client.get(f"/export/xlsx/{model_id}", headers=headers)
        assert xlsx.status_code == 200
        assert xlsx.content.startswith(b"PK")


def test_pdf_export_requires_authentication(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        response = client.get("/export/pdf/does-not-exist")
    assert response.status_code == 401


def test_generate_rejects_non_finite_revenue(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        headers = _register_and_login(client)
        response = client.post(
            "/generate",
            headers=headers,
            json={"monthly_revenue": "Infinity"},
        )
    assert response.status_code == 422


def test_partner_request_rejects_oversized_fields(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        response = client.post(
            "/partner-request",
            params={"name": "A" * 201, "email": "partner@example.com", "message": "Hi"},
        )
    assert response.status_code == 422


def test_security_headers_are_present_on_marketing_page(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        response = client.get("/marketing")
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert "camera=()" in response.headers["permissions-policy"]
    assert "Welcome to YourProformaSucks" in response.text


def test_partner_request_rejects_invalid_email(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        response = client.post(
            "/partner-request",
            params={"name": "Acme VC", "email": "not-an-email", "message": "Hello"},
        )
    assert response.status_code == 422


def test_partner_request_accepts_simple_email(monkeypatch, tmp_path):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "app.db")
    with TestClient(application.app) as client:
        response = client.post(
            "/partner-request",
            params={"name": "Acme VC", "email": "partner@example.com", "message": "Hello"},
        )
    assert response.status_code == 200
