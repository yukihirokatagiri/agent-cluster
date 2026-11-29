"""Run operator-approved Compose checks through a rootless Linux Docker engine."""

import argparse
import json
import logging
import os
import platform
import stat
import subprocess
import tarfile
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from pydantic import UUID4, Field

from agentcluster.client import ClientConfig
from agentcluster.compose_check import check
from agentcluster.protocol.v1 import ComposeClaim, ComposeRequest, JobResult


class ComposeConfig(ClientConfig):
    node_id: UUID4
    repository: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    checkout: Path
    image: str
    socket: Path


def select_rootless_engine(socket: Path) -> None:
    if platform.system() != "Linux" or os.geteuid() == 0:
        raise ValueError("Compose worker requires a non-root Linux identity")
    target = socket.resolve(strict=True)
    state = target.stat()
    if not stat.S_ISSOCK(state.st_mode) or state.st_uid != os.geteuid():
        raise ValueError("Docker socket must be owned by the worker")
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix://" + str(target)
    options = json.loads(
        subprocess.check_output(
            ["docker", "info", "--format", "{{json .SecurityOptions}}"],
            timeout=10,
        )
    )
    if "name=rootless" not in options:
        raise ValueError("a rootless Docker engine is required")


def run_once(client: httpx.Client, config: ComposeConfig) -> None:
    base = f"/v1/nodes/{config.node_id}/compose-checks/{config.repository}"
    response = client.post(base + "/claim").raise_for_status()
    if response.content == b"null":
        return
    claim = ComposeClaim.model_validate_json(response.content)
    request = claim.request
    output = None
    try:
        if request.repository != config.repository:
            raise ValueError("repository alias does not match the worker")
        check(config.checkout, request.commit, config.image, 300)
        output = "Python unittest passed in the isolated Compose workspace."
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        logging.warning("Compose check failed (%s)", type(exc).__name__)
    result = JobResult(protocol_version="1", attempt=claim.attempt, output=output)
    client.post(
        f"{base}/{claim.id}/result", content=result.model_dump_json()
    ).raise_for_status()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="mode", required=True)
    commands.add_parser("worker")
    submit = commands.add_parser("submit")
    submit.add_argument("repository")
    submit.add_argument("commit")
    submit.add_argument("--id", type=UUID)
    commands.add_parser("status").add_argument("id", type=UUID)
    args = parser.parse_args()
    try:
        data = args.config.read_bytes()
        if args.mode == "worker":
            config = ComposeConfig.model_validate_json(data)
            select_rootless_engine(config.socket)
            with config.connect() as client:
                while True:
                    try:
                        run_once(client, config)
                    except httpx.HTTPError as exc:
                        logging.warning(
                            "Compose API request failed (%s)", type(exc).__name__
                        )
                    time.sleep(5)
        else:
            with ClientConfig.model_validate_json(data).connect() as client:
                if args.mode == "submit":
                    request = ComposeRequest(
                        protocol_version="1",
                        repository=args.repository,
                        commit=args.commit,
                    )
                    job_id = args.id or uuid4()
                    print(job_id, flush=True)
                    client.put(
                        f"/v1/compose-checks/{job_id}",
                        content=request.model_dump_json(),
                    ).raise_for_status()
                else:
                    print(
                        client.get(f"/v1/compose-checks/{args.id}")
                        .raise_for_status()
                        .text
                    )
    except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError) as exc:
        parser.exit(1, f"Compose operation failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
