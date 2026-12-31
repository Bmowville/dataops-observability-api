from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi.testclient import TestClient

from app.api.weather import JOB, REPO

URL = "/api/v1/weather-runs"
AUTH = {"Authorization": "Bearer sample"}
CLAIMS = {
    "repository": REPO,
    "repository_id": "1126352293",
    "repository_owner_id": "177347643",
    "ref": "refs/heads/main",
    "workflow_ref": JOB,
    "event_name": "schedule",
    "run_id": "123",
    "run_attempt": "1",
}


def test_reject_unverified(client: TestClient) -> None:
    body = {"outcome": "passed"}
    assert client.post(URL, json=body).status_code == 401
    assert client.post(URL, json=body, headers=AUTH).status_code == 401


@pytest.mark.parametrize(
    "field",
    [
        "repository",
        "repository_id",
        "repository_owner_id",
        "ref",
        "workflow_ref",
        "event_name",
        "run_id",
        "run_attempt",
    ],
)
def test_wrong_job(client: TestClient, field: str) -> None:
    with (
        patch("app.api.weather.keys"),
        patch.object(jwt, "decode", return_value={**CLAIMS, field: "wrong"}),
    ):
        assert client.post(URL, headers=AUTH, json={"outcome": "passed"}).status_code == 403
    assert client.get("/api/v1/pipeline-runs").json() == []


@patch("app.api.weather.keys")
@patch("app.api.weather.jwt.decode")
def test_single_report_per_attempt(decode: MagicMock, keys: MagicMock, client: TestClient) -> None:
    decode.return_value = CLAIMS
    body = {"outcome": "passed"}
    created = client.post(URL, headers=AUTH, json=body)
    assert created.status_code == 200
    assert client.post(URL, headers=AUTH, json=body).json() == created.json()
    assert client.post(URL, headers=AUTH, json={"outcome": "other"}).status_code == 422
    assert client.post(URL, headers=AUTH, json={**body, "name": "other"}).status_code == 422
    rows = client.get("/api/v1/pipeline-runs").json()
    assert len(rows) == 1 and rows[0]["records_processed"] == 4
    checks = client.get(f"/api/v1/pipeline-runs/{created.json()['id']}/quality-checks").json()
    assert len(checks) == 4
    assert all(check["status"] == "passed" for check in checks)
    decode.return_value = {**CLAIMS, "run_attempt": "2", "event_name": "workflow_dispatch"}
    failed = client.post(URL, headers=AUTH, json={"outcome": "measurements"})
    assert failed.status_code == 200
    checks = client.get(f"/api/v1/pipeline-runs/{failed.json()['id']}/quality-checks").json()
    assert [c["status"] for c in checks].count("failed") == 1 and len(checks) == 3
    assert client.get("/api/v1/pipeline-runs").json()[0]["status"] == "failed"
