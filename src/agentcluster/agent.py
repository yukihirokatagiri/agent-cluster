"""Report local discovery and periodic snapshots to a trusted controller."""

import argparse
import logging
import platform
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import UUID4, Field, ValidationError

from agentcluster import __version__
from agentcluster.client import ClientConfig
from agentcluster.discovery import discover, sample_resources
from agentcluster.protocol.v1 import (
    Heartbeat,
    NodeIdentity,
    Registration,
    WorkspaceClaim,
    WorkspaceResult,
)


class AgentConfig(ClientConfig):
    node_id: UUID4
    workspace: Path
    heartbeat_seconds: int = Field(default=5, ge=1)
    refresh_seconds: int = Field(default=300, ge=1)


def report(client: httpx.Client, config: AgentConfig, register: bool) -> None:
    base = f"/v1/nodes/{config.node_id}"
    if register:
        inventory = discover(config.workspace)
        identity = NodeIdentity(
            protocol_version="1",
            node_id=config.node_id,
            hostname=platform.node(),
            os=inventory.os,
            architecture=inventory.architecture or "unknown",
            agent_version=__version__,
        )
        document = Registration(
            protocol_version="1",
            identity=identity,
            hardware=inventory.hardware,
            runtimes=inventory.runtimes,
            snapshot=inventory.snapshot,
        )
        response = client.put(
            base + "/registration",
            content=document.model_dump_json(),
            headers={"Content-Type": "application/json"},
        )
    else:
        heartbeat = Heartbeat(
            protocol_version="1",
            node_id=config.node_id,
            snapshot=sample_resources(config.workspace)[2],
        )
        response = client.post(
            base + "/heartbeat",
            content=heartbeat.model_dump_json(),
            headers={"Content-Type": "application/json"},
        )
    response.raise_for_status()


def run_agent(config: AgentConfig) -> None:
    refresh_at = 0.0
    delay = config.heartbeat_seconds
    pending: WorkspaceAttempt | None = None
    with config.connect() as client:
        while True:
            register = time.monotonic() >= refresh_at
            try:
                report(client, config, register)
                if pending is None:
                    pending = claim_workspace_check(client, config)
                if pending and time.monotonic() >= pending.ready_at:
                    finish_workspace_check(client, config, pending.job)
                    pending = None
            except httpx.HTTPError as exc:
                logging.warning(
                    "Controller request failed (%s), retrying", type(exc).__name__
                )
                refresh_at = 0
                time.sleep(delay)
                delay = min(60, delay * 2)
            else:
                if register:
                    refresh_at = time.monotonic() + config.refresh_seconds
                delay = config.heartbeat_seconds
                time.sleep(delay)


@dataclass(frozen=True)
class WorkspaceAttempt:
    job: WorkspaceClaim
    ready_at: float


def claim_workspace_check(
    client: httpx.Client, config: AgentConfig
) -> WorkspaceAttempt | None:
    base = f"/v1/nodes/{config.node_id}/workspace-checks"
    claim = client.post(base + "/claim", params={"supports_hold": "true"})
    claim.raise_for_status()
    if claim.json() is None:
        return None
    job = WorkspaceClaim.model_validate_json(claim.content)
    return WorkspaceAttempt(job, time.monotonic() + job.hold_seconds)


def finish_workspace_check(
    client: httpx.Client, config: AgentConfig, job: WorkspaceClaim
) -> None:
    try:
        available = shutil.disk_usage(config.workspace).free
    except OSError:
        available = None
    result = WorkspaceResult(
        protocol_version="1", attempt=job.attempt, available_bytes=available
    )
    response = client.post(
        f"/v1/nodes/{config.node_id}/workspace-checks/{job.id}/result",
        content=result.model_dump_json(),
    )
    if response.status_code != 409:
        response.raise_for_status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    try:
        config = AgentConfig.model_validate_json(args.config.read_bytes())
    except (ValidationError, OSError) as exc:
        parser.exit(1, f"Invalid agent configuration ({type(exc).__name__})\n")
    run_agent(config)


if __name__ == "__main__":
    main()
