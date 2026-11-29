"""Idle connections must not be closed by both ends at the same moment.

Agents report every five seconds. With httpx and uvicorn both closing idle
connections after five seconds, a report could be sent just as the controller
closed the connection and fail with RemoteProtocolError.
"""

import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import HttpUrl, SecretStr

from agentcluster import client as client_module
from agentcluster.agent import AgentConfig

AGENT_INTERVAL = AgentConfig.model_fields["heartbeat_seconds"].default


def test_clients_drop_idle_connections_well_before_the_agent_interval() -> None:
    assert client_module.IDLE_CONNECTION_SECONDS < AGENT_INTERVAL - 1
    captured: dict[str, Any] = {}

    def fake_client(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    config = client_module.ClientConfig.model_construct(
        url=HttpUrl("https://controller.example.test"),
        ca_file=Path("unused"),
        token=SecretStr("t" * 32),
    )
    with (
        patch("agentcluster.client.ssl.create_default_context"),
        patch("agentcluster.client.httpx.Client", fake_client),
    ):
        config.connect()
    limits = captured["limits"]
    assert limits.keepalive_expiry == client_module.IDLE_CONNECTION_SECONDS
    # the library's own pool sizes are kept
    assert limits == httpx.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=client_module.IDLE_CONNECTION_SECONDS,
    )


def test_the_controller_keeps_idle_connections_longer_than_clients_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("fastapi")
    pytest.importorskip("uvicorn")
    from agentcluster import controller

    access = tmp_path / "access.json"
    access.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        ["controller", "--access", str(access), "--cert", "c", "--key", "k"],
    )
    monkeypatch.delenv("DASHBOARD_NETWORK", raising=False)
    monkeypatch.delenv("AC_ADO_PROJECTS", raising=False)
    monkeypatch.delenv("AC_ADO_CREDENTIAL_FILE", raising=False)
    with (
        patch.object(controller.Access, "model_validate_json"),
        patch.object(controller, "Registry"),
        patch.object(controller, "create_app"),
        patch("uvicorn.run") as run,
    ):
        controller.main()
    keep_alive = run.call_args.kwargs["timeout_keep_alive"]
    # longer than the agents' longest retry delay (60 s)
    assert keep_alive == controller.KEEP_ALIVE_SECONDS > 60
