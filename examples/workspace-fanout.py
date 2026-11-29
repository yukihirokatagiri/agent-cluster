"""Build a parallel workspace-check workflow from agentcluster-nodes JSON."""

import argparse
import json
import sys
from uuid import UUID

from agentcluster.protocol.v1 import WorkspaceRequest
from agentcluster.workflow import Workflow, WorkspaceStep


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--include-offline",
        action="store_true",
        help="also queue checks for registered nodes that are currently offline",
    )
    parser.add_argument("--seconds", type=int, default=30, metavar="0..60")
    args = parser.parse_args()
    if not 0 <= args.seconds <= 60:
        parser.error("--seconds must be between 0 and 60")
    nodes = json.load(sys.stdin)
    targets = [
        UUID(node["identity"]["node_id"])
        for node in nodes
        if node["online"] or args.include_offline
    ]
    if not targets:
        parser.error("no eligible nodes in the registry snapshot")
    workflow = Workflow(
        steps=tuple(
            WorkspaceStep(
                name=f"workspace-{node_id}",
                kind="workspace",
                request=WorkspaceRequest(
                    protocol_version="1", node_id=node_id, hold_seconds=args.seconds
                ),
            )
            for node_id in targets
        )
    )
    print(workflow.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
