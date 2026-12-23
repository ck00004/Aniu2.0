"""Shared offline test fixtures."""

import pytest


@pytest.fixture
def api(monkeypatch, tmp_path):
    """Authenticated research API backed by an isolated database."""
    from test_automation_session import create_test_client, reset_db_state

    try:
        with create_test_client(monkeypatch, tmp_path) as client:
            assert client.get("/api/aniu/research").status_code == 401
            token = client.post(
                "/api/aniu/login", json={"password": "release-pass"}
            ).json()["token"]
            client.headers["Authorization"] = f"Bearer {token}"
            yield client
    finally:
        reset_db_state()
