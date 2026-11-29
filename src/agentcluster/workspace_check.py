"""Submit, inspect, or cancel a workspace check."""

import argparse
import json
from pathlib import Path
from uuid import UUID, uuid4

import httpx
from pydantic import ValidationError

from agentcluster.client import ClientConfig


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("--id", type=UUID, default=None)
    for command in ("status", "cancel"):
        commands.add_parser(command).add_argument("job_id", type=UUID)
    args = parser.parse_args()
    job_id = (args.id or uuid4()) if args.command == "submit" else args.job_id
    path = f"/v1/workspace-checks/{job_id}"
    try:
        config = ClientConfig.model_validate_json(args.config.read_bytes())
        with config.connect() as client:
            if args.command == "submit":
                # Preserve the ID if the network fails after the server accepts the job.
                print(job_id, flush=True)
                client.put(path).raise_for_status()
            elif args.command == "cancel":
                client.post(path + "/cancel").raise_for_status()
            else:
                result = client.get(path).raise_for_status().json()
                print(json.dumps(result, indent=2))
    except httpx.HTTPStatusError as exc:
        parser.exit(1, f"Controller returned HTTP {exc.response.status_code}\n")
    except (OSError, ValidationError, httpx.HTTPError) as exc:
        parser.exit(1, f"Controller unavailable ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
