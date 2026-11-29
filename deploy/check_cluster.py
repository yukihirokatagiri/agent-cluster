"""Verify enrolled IDs against the HTTPS registry and run per-node workspace checks."""

import argparse
import json
import time
from pathlib import Path
from uuid import uuid4

import httpx

from agentcluster.client import ClientConfig


def check(state: Path, nodes: list[str], action: str, selected: str | None) -> None:
    wanted = {
        json.loads((state / "nodes" / (node + ".json")).read_text())["node_id"]: node
        for node in nodes
    }
    if len(wanted) != len(nodes):
        raise ValueError("duplicate enrolled IDs")
    reader = ClientConfig.model_validate_json((state / "reader.json").read_bytes())
    with reader.connect() as client:
        jobs = {}
        if action == "jobs":
            operator = ClientConfig.model_validate_json(
                (state / "operator.json").read_bytes()
            )
            with operator.connect() as submitter:
                for node_id in wanted:
                    job = str(uuid4())
                    submitter.put(
                        f"/v1/nodes/{node_id}/workspace-checks/{job}"
                    ).raise_for_status()
                    jobs[node_id] = job
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            try:
                response = client.get("/v1/nodes")
                response.raise_for_status()
                rows = {n["identity"]["node_id"]: n for n in response.json()}
                if action == "jobs":
                    results = {}
                    for node_id, job in jobs.items():
                        result = client.get(f"/v1/workspace-checks/{job}")
                        result.raise_for_status()
                        entry = result.json()
                        if entry["node_id"] != node_id or entry["status"] == "failed":
                            raise RuntimeError(
                                "job failed or returned a different node"
                            )
                        if entry["status"] == "succeeded":
                            results[wanted[node_id]] = entry["available_bytes"]
                    if len(results) == len(jobs):
                        print(
                            "workspace checks succeeded",
                            json.dumps(results, sort_keys=True),
                        )
                        return
                elif wanted.keys() <= rows.keys() and all(
                    rows[n]["online"] == (alias != selected)
                    and rows[n]["hardware"]["memory_total_bytes"]
                    and rows[n]["hardware"]["logical_cores"]
                    for n, alias in wanted.items()
                ):
                    print(
                        json.dumps(
                            {
                                alias: {
                                    "online": rows[n]["online"],
                                    "logical_cores": rows[n]["hardware"][
                                        "logical_cores"
                                    ],
                                    "memory_bytes": rows[n]["hardware"][
                                        "memory_total_bytes"
                                    ],
                                    "gpu_probe": rows[n]["hardware"]["gpu_probe"],
                                    "gpu_count": len(rows[n]["hardware"]["gpus"])
                                    if rows[n]["hardware"]["gpus"] is not None
                                    else None,
                                }
                                for n, alias in wanted.items()
                            }
                        )
                    )
                    return
            except httpx.TransportError:
                pass
            time.sleep(2)
    raise SystemExit("acceptance timed out")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--action", choices=["status", "jobs"], default="status")
    parser.add_argument("--offline")
    parser.add_argument("nodes", nargs="+")
    args = parser.parse_args()
    check(args.state, args.nodes, args.action, args.offline)
