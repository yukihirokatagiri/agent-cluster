"""Create or extend private deployment state on the trusted Ansible control host."""

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4


def write(path: Path, value: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        file.write(value)
    os.replace(file.name, path)


def secret(path: Path) -> str:
    if not path.exists():
        write(path, secrets.token_hex(32) + "\n")
    return path.read_text().strip()


def routed_workers(
    root: Path, url: str, kind: str, field: str, pairs: list[list[str]]
) -> dict[str, dict[str, str]]:
    directory = root / (kind + "-workers")
    directory.mkdir(exist_ok=True)
    for alias, node in pairs:
        path = directory / (alias + "." + node + ".json")
        if not path.exists():
            enrolled = json.loads((root / "nodes" / (node + ".json")).read_text())
            write(
                path,
                json.dumps(
                    {
                        "url": url,
                        "node_id": enrolled["node_id"],
                        field: alias,
                        "token": secrets.token_hex(32),
                        "ca_file": f"/etc/agentcluster-{kind}/ca.crt",
                    }
                ),
            )
    digests: dict[str, dict[str, str]] = {}
    for path in directory.glob("*.json"):
        config = json.loads(path.read_text())
        digests.setdefault(config[field], {})[config["node_id"]] = hashlib.sha256(
            config["token"].encode()
        ).hexdigest()
    return digests


def enroll(
    root: Path,
    address: str,
    nodes: list[str],
    review_nodes: list[str],
    compose_workers: list[str],
    inference_workers: list[str],
) -> None:
    ip = ipaddress.IPv4Address(address)
    url = f"https://{ip}:8443"
    for node in nodes:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", node):
            raise ValueError("unsupported inventory alias")
    if not set(review_nodes) <= set(nodes):
        raise ValueError("review workers must be among the enrolled nodes")
    compose_pairs = [value.split("=", 1) for value in compose_workers]
    inference_pairs = [value.split("=", 1) for value in inference_workers]
    for pair in compose_pairs + inference_pairs:
        if (
            len(pair) != 2
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pair[0])
            or pair[1] not in nodes
        ):
            raise ValueError("routed worker must be ALIAS=NODE")
    os.umask(0o077)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        raise ValueError("state directory must be private")

    def tls(*args: str) -> None:
        subprocess.run(
            ["openssl", *args],
            cwd=root,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (root / "ca.crt").exists():
            if (root / "ca.key").exists():
                raise ValueError("incomplete CA state; inspect before retrying")
            tls(
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-keyout",
                "ca.key",
                "-out",
                "ca.crt",
                "-days",
                "3650",
                "-subj",
                "/CN=AgentCluster local CA",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
            )
        if not (root / "server.crt").exists():
            tls(
                "req",
                "-new",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-keyout",
                "server.key",
                "-out",
                "server.csr",
                "-subj",
                "/CN=AgentCluster controller",
            )
            write(
                root / "server.ext",
                f"subjectAltName=IP:{ip}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n",
            )
            tls(
                "x509",
                "-req",
                "-in",
                "server.csr",
                "-CA",
                "ca.crt",
                "-CAkey",
                "ca.key",
                "-CAcreateserial",
                "-days",
                "365",
                "-extfile",
                "server.ext",
                "-out",
                "server.crt",
            )
        tls("verify", "-CAfile", "ca.crt", "-verify_ip", address, "server.crt")
        config_path = root / "reader.json"
        if config_path.exists() and json.loads(config_path.read_text())["url"] != url:
            raise ValueError("controller address differs from existing state")
        reader = secret(root / "reader.token")
        operator = secret(root / "operator.token")
        write(
            root / "operator.json",
            json.dumps(
                {
                    "url": url,
                    "token": operator,
                    "ca_file": str((root / "ca.crt").resolve()),
                }
            ),
        )
        write(
            config_path,
            json.dumps(
                {
                    "url": url,
                    "token": reader,
                    "ca_file": str((root / "ca.crt").resolve()),
                }
            ),
        )
        secret(root / "db-owner")
        dbpass = secret(root / "db-password")
        write(root / "pgpass", f"db:5432:agentcluster:agentcluster:{dbpass}\n")
        directory = root / "nodes"
        directory.mkdir(exist_ok=True)
        for node in nodes:
            path = directory / (node + ".json")
            if not path.exists():
                write(
                    path,
                    json.dumps(
                        {
                            "node_id": str(uuid4()),
                            "token": secrets.token_hex(32),
                            "url": url,
                            "ca_file": "/etc/agentcluster/ca.crt",
                            "workspace": "/var/lib/agentcluster",
                        }
                    ),
                )
        digests = {}
        for path in directory.glob("*.json"):
            config = json.loads(path.read_text())
            digests[config["node_id"]] = hashlib.sha256(
                config["token"].encode()
            ).hexdigest()
        review_dir = root / "reviews"
        review_dir.mkdir(exist_ok=True)
        for node in review_nodes:
            path = review_dir / (node + ".json")
            if not path.exists():
                enrolled = json.loads((directory / (node + ".json")).read_text())
                write(
                    path,
                    json.dumps(
                        {
                            "url": url,
                            "node_id": enrolled["node_id"],
                            "token": secrets.token_hex(32),
                            "ca_file": "/etc/agentcluster-review/ca.crt",
                        }
                    ),
                )
        review_digests = {}
        for path in review_dir.glob("*.json"):
            config = json.loads(path.read_text())
            review_digests[config["node_id"]] = hashlib.sha256(
                config["token"].encode()
            ).hexdigest()
        compose_digests = routed_workers(
            root, url, "compose", "repository", compose_pairs
        )
        inference_digests = routed_workers(
            root, url, "inference", "model", inference_pairs
        )
        write(
            root / "access.json",
            json.dumps(
                {
                    "reader": hashlib.sha256(reader.encode()).hexdigest(),
                    "operator": hashlib.sha256(operator.encode()).hexdigest(),
                    "nodes": digests,
                    "review_workers": review_digests,
                    "compose_workers": compose_digests,
                    "inference_workers": inference_digests,
                }
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--address", required=True)
    parser.add_argument("nodes", nargs="+")
    parser.add_argument("--review-worker", action="append", default=[])
    parser.add_argument("--compose-worker", action="append", default=[])
    parser.add_argument("--inference-worker", action="append", default=[])
    args = parser.parse_args()
    enroll(
        args.state,
        args.address,
        args.nodes,
        args.review_worker,
        args.compose_worker,
        args.inference_worker,
    )
