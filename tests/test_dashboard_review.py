import json
from hashlib import sha256
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient

from agentcluster.controller import Access, create_app
from agentcluster.registry import Registry


def test_dashboard_review_requires_settings_session_and_limits_output() -> None:
    registry = Mock(spec=Registry)
    report = {"summary": "A review was completed.", "findings": [], "limitations": []}
    registry.worker_job.return_value = {
        "status": "succeeded",
        "output": json.dumps(report),
        "attempts": ["private"],
    }
    access = Access(
        reader=sha256(b"read").hexdigest(),
        operator=sha256(b"write").hexdigest(),
        nodes={},
    )
    integrations = "/v1/integrations"
    job_id = uuid4()
    url = f"{integrations}/reviews/{job_id}"
    origin = {"Origin": "https://dashboard.test"}
    with TestClient(
        create_app(registry, access), base_url="https://dashboard.test"
    ) as client:
        assert client.get(url).status_code == 401
        assert (
            client.get(url, headers={"Authorization": "Bearer read"}).status_code == 401
        )
        registry.worker_job.assert_not_called()
        ticket = client.post(
            integrations + "/session-ticket", headers={"Authorization": "Bearer write"}
        ).json()
        assert (
            client.post(
                integrations + "/session", headers=origin, json=ticket
            ).status_code
            == 204
        )
        result = client.get(url)
        assert result.headers["Cache-Control"] == "no-store"
        assert result.json() == {"status": "succeeded", "report": report}
        registry.worker_job.assert_called_once_with(job_id, "review")
        registry.worker_job.return_value = {
            "status": "succeeded",
            "output": "Unstructured review",
        }
        assert client.get(url).json() == {"status": "succeeded", "report": None}
        assert (
            client.delete(integrations + "/session", headers=origin).status_code == 204
        )
        assert client.get(url).status_code == 401
