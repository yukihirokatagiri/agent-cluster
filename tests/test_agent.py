from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4, uuid5

import httpx
import pytest

from agentcluster import agent
from agentcluster.agent import AgentConfig


def test_workspace_hold_keeps_reporting_until_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    node_id, attempt = uuid4(), uuid4()
    job_id = uuid5(uuid4(), f"workspace-{node_id}")
    config = AgentConfig.model_validate(
        {
            "url": "https://controller.test",
            "ca_file": tmp_path / "ca.pem",
            "token": "agent-token",
            "node_id": node_id,
            "workspace": tmp_path,
        }
    )
    now = 0
    event_times: list[int] = []
    claim_times: list[int] = []
    result_times: list[int] = []

    class StopAgent(Exception):
        pass

    def sleep(seconds: int) -> None:
        nonlocal now
        now += seconds
        if now > 30:
            raise StopAgent

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/claim"):
            assert request.url.params["supports_hold"] == "true"
            claim_times.append(now)
            return httpx.Response(
                200,
                json={"id": str(job_id), "attempt": str(attempt), "hold_seconds": 30},
            )
        assert request.url.path.endswith(f"/{job_id}/result")
        assert str(attempt).encode() in request.content
        result_times.append(now)
        return httpx.Response(204)

    monkeypatch.setattr(agent, "time", Mock(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(agent, "report", lambda *_: event_times.append(now))
    monkeypatch.setattr(
        AgentConfig,
        "connect",
        lambda _: httpx.Client(
            base_url="https://controller.test", transport=httpx.MockTransport(handle)
        ),
    )
    with pytest.raises(StopAgent):
        agent.run_agent(config)
    assert claim_times == [0]
    assert result_times == [30]
    assert event_times == [0, 5, 10, 15, 20, 25, 30]
